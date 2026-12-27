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
from . import mcpserver
from . import slicer as S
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
    lib = PresetLibrary(studio.profiles_dir)
    kind = args.kind
    query = args.query or ""
    if not query and args.printer:
        query = str((cfg.get("printers") or {}).get(args.printer, {}).get("model") or "")
    names = lib.list(kind, query)
    if args.json:
        _print_json({"kind": kind, "query": query, "count": len(names), "presets": names})
        return 0
    print(f"{kind} 预设（关键词 {query!r}，共 {len(names)} 个）：")
    for n in names:
        print("  " + n)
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
        job = S.slice_model(cfg, model_path=args.model, printer=args.printer, process=args.process,
                            filaments=args.filament or None, plate=args.plate,
                            arrange=not args.no_arrange, orient=args.orient, overrides=overrides or None)
    except (PresetError, S.SliceError, FileNotFoundError, RuntimeError) as exc:
        print(f"切片失败：{exc}", file=sys.stderr)
        return 1
    summ = S.slice_summary(job)
    jdir = C.jobs_dir(cfg) / job["job_id"]
    summ["job_dir"] = str(jdir)
    summ["abs_gcode_3mf"] = str(jdir / job["artifacts"]["gcode_3mf"])
    if args.json:
        _print_json(summ)
        return 0
    print(f"切片完成 ✔  job {summ['job_id']}")
    print(f"  打印机    {summ['printer']}   工艺 {summ['process']}")
    print(f"  耗材      {', '.join(summ['filaments'] or [])}")
    print(f"  预计时间  {summ['predicted_time_text']}（{summ['predicted_time_s']} 秒）   耗材 {summ['weight_g']} g")
    print(f"  产物      {summ['abs_gcode_3mf']}")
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
        print(f"{s['job_id']}  {s['status']:<7} {s['printer']:<4} {s['model'] or '':<24} {s['predicted_time_text']:<10} {s['weight_g']}g")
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
    sp.add_argument("--plate", type=int, default=1)
    sp.add_argument("--no-arrange", action="store_true")
    sp.add_argument("--orient", action="store_true")
    sp.add_argument("--override", action="append", help="工艺参数覆盖 key=value，可重复")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_slice)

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
