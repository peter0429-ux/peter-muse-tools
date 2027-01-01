"""bambu-muse 的 Streamable HTTP MCP 服务（零第三方依赖，仅标准库）。

协议要点（MCP 2025-03-26 / 2025-06-18 Streamable HTTP 的无状态子集）：
  * 单一端点 POST /mcp，JSON-RPC 2.0；带 Authorization: Bearer <token>
  * 通知（无 id）返回 202 Accepted；请求返回 application/json
  * GET /mcp 返回 405（本服务不主动开 SSE 流）；DELETE /mcp 返回 200
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from . import __version__
from . import cloud
from . import config as C
from . import diagnose
from . import jobs as J
from . import slicer as S
from . import sync
from . import wiki as WK
from . import workflow as W
from .presets import PresetError
from .studio import locate

MAX_BODY = 120 * 1024 * 1024
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
UPLOAD_EXTS = {".stl", ".3mf", ".step", ".stp", ".obj"}
_SLICE_LOCK = threading.Lock()

INSTRUCTIONS = (
    "bambu-muse：云电脑上的拓竹 3D 打印工具。切片由本机 Bambu Studio 命令行完成；"
    "派发/起打/状态/暂停走拓竹云（打印机保持云模式，Handy 照常可用，需要已安装云引擎）。"
    "bambu_slice 是完整流程：先同步打印机实时状态（云引擎 get_status）核对耗材与喷嘴是否和切片设置一致"
    "（AMS 槽位 A1–D4 与外挂料盘 254/255 都算候选；能自动改的会改并记入 changes；在线但对不上会拒绝切片并说明原因）"
    "→ 切片 → 自动检查（越界/空盘/悬垂/切片器警告）并在可修正时自动重切 → 生成预览图、检查卡片 card.html、并实时查一遍拓竹 Wiki。"
    "bambu_slice 的返回是一张给用户看的检查承诺：一定把预览图/卡片、预计时间、耗材、改了什么（changes）和警告（warnings）"
    "如实转告用户，用户确认后才继续。流程：1) bambu_slice；2) 给用户看预览图与卡片并等确认；"
    "3) bambu_preflight_print(job_id=...) 拿 preview_id（传 job_id 会自动带上切片时核对出的槽位映射；"
    "含外挂料盘 254/255 时只能用 ams_mapping，不能用 ams_slot）；"
    "4) 紧接着 bambu_print(preview_id=..., confirm=true) 起打（槽位与 preflight 保持一致；也可只传 job_id，服务会复用该任务上次 preflight 的 preview_id 与槽位映射）；"
    "5) bambu_status 看进度（spools 字段列出 AMS 与外挂料盘，带品牌名 brand 与型号 ID；nozzle_units / nozzle_summary 是"
    "按打印机实际左右校正过的喷嘴（extruder 1=左主喷嘴、2=右辅助喷嘴，side_label 中文标签）——引擎自带的 markdown 里 "
    "Right/Left extruder 标签与 X2D 实际左右相反，喷嘴左右一律以 nozzle_units / nozzle_summary 为准）。"
    "双喷嘴机型（X2D/H2D）切片前会按打印机实际喷嘴流量（标准/高流量）和耗材所在槽位自动对齐 nozzle_volume_type 与 filament_map（1=左、2=右），避免起打后因喷嘴设置不一致暂停（05FE_803C）。"
    "起打、暂停、继续、停止都必须带 confirm=true，且这些调用会自动附带 Wiki 建议（wiki 字段）。"
    "需要查资料时用 bambu_wiki_search / bambu_wiki_read 读拓竹官方 wiki。"
)


class ToolError(Exception):
    pass


# --------------------------------------------------------------------------- #
# 工具实现
# --------------------------------------------------------------------------- #

def _uploads_dir() -> Path:
    d = C.data_dir() / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_upload(filename: str, content_b64: str) -> dict:
    name = Path(str(filename or "")).name
    ext = Path(name).suffix.lower()
    if not name or ext not in UPLOAD_EXTS:
        raise ToolError(f"只接受 {'/'.join(sorted(UPLOAD_EXTS))} 文件，收到：{filename!r}")
    try:
        raw = base64.b64decode(content_b64, validate=False)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"content_base64 解码失败：{exc}") from exc
    if not raw:
        raise ToolError("文件内容为空")
    if len(raw) > 80 * 1024 * 1024:
        raise ToolError("模型过大（>80MB），请直接放到云电脑上用 bambu_slice 的 model_path")
    stem = J.safe_stem(name)
    target = _uploads_dir() / f"{stem}{ext}"
    i = 1
    while target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() != hashlib.sha256(raw).hexdigest():
        i += 1
        target = _uploads_dir() / f"{stem}_{i}{ext}"
    target.write_bytes(raw)
    return {"path": str(target), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _printer_conf(cfg: dict, key: str) -> dict:
    printers = cfg.get("printers") or {}
    if key not in printers:
        raise ToolError(f"未知打印机 {key!r}；配置里有：{', '.join(printers)}")
    return printers[key]


def t_doctor(cfg: dict, args: dict) -> dict:
    return diagnose.report(cfg)


def t_printers(cfg: dict, args: dict) -> dict:
    printers = cfg.get("printers") or {}
    return {
        "default": cfg.get("default_printer"),
            "printers": [{
            "key": k, "label": v.get("label") or v.get("model"), "model": v.get("model"),
            "default_process": v.get("process_preset"), "default_filament": v.get("filament_preset"),
            "external_spool": v.get("external_spool") or "auto",
        } for k, v in printers.items()],
    }


def t_list_presets(cfg: dict, args: dict) -> dict:
    kind = args.get("kind") or "process"
    if kind not in ("machine", "process", "filament"):
        raise ToolError("kind 只能是 machine / process / filament")
    studio, lib = _env(cfg)
    query = (args.get("query") or "").strip()
    if not query and args.get("printer"):
        query = str(_printer_conf(cfg, args["printer"]).get("model") or "")
    names = lib.list(kind, query)
    all_user = [n for n in lib.list(kind) if lib.origin(kind, n) == "user"]
    return {"kind": kind, "query": query, "count": len(names), "presets": names[:120], "truncated": len(names) > 120,
            "user_presets": all_user[:120], "user_count": len(all_user),
            "user_dirs": [str(d) for d in getattr(lib, "user_dirs", [])]}


def _env(cfg: dict):
    try:
        return S.load_env(cfg)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(str(exc)) from exc


def t_upload_model(cfg: dict, args: dict) -> dict:
    return _save_upload(args.get("filename", ""), args.get("content_base64", ""))


def t_slice(cfg: dict, args: dict) -> dict:
    model_path = args.get("model_path")
    if not model_path and args.get("model_base64"):
        if not args.get("filename"):
            raise ToolError("传 model_base64 时必须同时给 filename（带扩展名，如 cube.stl）")
        model_path = _save_upload(args["filename"], args["model_base64"])["path"]
    if not model_path:
        raise ToolError("需要 model_path（云电脑上的文件路径）或 model_base64 + filename")
    t0 = time.time()
    with _SLICE_LOCK:
        try:
            job = W.slice_with_review(
                cfg, model_path=model_path, printer=args.get("printer"),
                process=args.get("process"), filaments=args.get("filaments") or None,
                plate=int(args.get("plate") or 1),
                arrange=bool(args.get("arrange", True)),
                orient=bool(args.get("orient", False)),
                overrides=args.get("overrides") or None,
                auto_fix=bool(args.get("auto_fix", True)),
                sync_enabled=bool(args.get("sync", True)),
                wiki_enabled=bool(args.get("wiki", True)),
                ams_slot=args.get("ams_slot"), ams_mapping=args.get("ams_mapping") or None,
            )
        except (PresetError, S.SliceError) as exc:
            raise ToolError(str(exc)) from exc
    out = W.result_view(cfg, job)
    out["elapsed_s"] = round(time.time() - t0, 1)
    # 返回：文字（结构化数据 + markdown 摘要）+ 预览图（PNG，base64）给用户直接看
    content: list[dict] = [{"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=1, default=str)}]
    pv = Path(out.get("abs_preview_png") or "")
    if out.get("abs_preview_png") and pv.is_file():
        try:
            content.append({"type": "image", "data": base64.b64encode(pv.read_bytes()).decode("ascii"),
                            "mimeType": "image/png"})
        except OSError:
            pass
    return {"__content__": content, "structured": out}


def t_jobs(cfg: dict, args: dict) -> dict:
    limit = max(1, min(int(args.get("limit") or 20), 100))
    items = [S.slice_summary(j) for j in J.list_jobs(cfg, limit)]
    return {"count": len(items), "jobs": items}


def t_job(cfg: dict, args: dict) -> dict:
    job = J.load(cfg, str(args.get("job_id") or ""))
    if not job:
        raise ToolError(f"找不到 job：{args.get('job_id')!r}")
    return W.enrich_job_view(cfg, job)


def _engine_result(raw: dict) -> dict:
    content = raw.get("content") or []
    has_media = any(isinstance(c, dict) and c.get("type") != "text" for c in content)
    if has_media:
        return {"__content__": content, "isError": bool(raw.get("isError"))}
    n = cloud.normalize_call(raw)
    out: dict = {"ok": n["ok"], "text": n["text"]}
    if n["structured"] is not None:
        out["structured"] = n["structured"]
    return out


def _engine(cfg: dict) -> cloud.Engine:
    return cloud.Engine(cfg)


def _engine_call(cfg: dict, tool: str, arguments: dict | None) -> dict:
    try:
        raw = _engine(cfg).call(tool, arguments or {})
    except cloud.EngineError as exc:
        raise ToolError(str(exc)) from exc
    return _engine_result(raw)


def _need_confirm(args: dict) -> None:
    if args.get("confirm") is not True:
        raise ToolError("这是不可逆的打印机动作，必须显式传 confirm=true 才会执行；请先向用户确认。")


def _printer_model(cfg: dict, printer_key) -> str:
    printers = cfg.get("printers") or {}
    key = printer_key if printer_key in printers else (
        cfg.get("default_printer") if cfg.get("default_printer") in printers else next(iter(printers), None))
    return str((printers.get(key) or {}).get("model") or "") if key else ""


def _wiki_ref(cfg: dict, action: str, *, printer=None, material: str = "") -> dict | None:
    """调一次 wiki（实时搜索 + 读页）。wiki 关闭/失败都只返回 ok=False，绝不抛错、不拦主流程。"""
    if not action:
        return None
    try:
        adv = WK.advice(cfg, action, model=_printer_model(cfg, printer), material=material)
    except Exception as exc:  # noqa: BLE001
        adv = {"ok": False, "action": action, "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "queries": [], "pages": [], "tips": [], "reason": f"wiki 查询异常：{exc}"}
    return {k: adv.get(k) for k in ("ok", "action", "checked_at", "queries", "pages", "tips", "reason")}


def _attach_wiki(cfg: dict, out, action: str, *, printer=None, material: str = ""):
    if isinstance(out, dict) and "__content__" not in out:
        ref = _wiki_ref(cfg, action, printer=printer, material=material)
        if ref is not None:
            out["wiki"] = ref
    return out


# 引擎工具 → wiki 动作（bambu_engine_call 透传时也自动查一遍）
_ENGINE_WIKI_ACTION = {
    "print_file": "print", "start_print": "print", "start_prints": "print",
    "preflight_print": "preflight", "prepare_reprint": "preflight", "slice_for_print": "slice",
    "get_status": "status", "watch_print": "status",
    "pause_print": "control", "resume_print": "control", "stop_print": "control",
}


def _spool_row(t: dict) -> dict:
    return {k: t.get(k) for k in ("slot", "label", "material", "subtype", "filament_id", "color", "remain",
                                  "brand", "brand_preset", "brand_source", "brand_note", "brand_ok",
                                  "temp_min", "temp_max", "external")}


def _spools_view(snap: dict) -> dict:
    """给 Muse 看的耗材位置汇总：AMS 已装槽位 + 外挂料盘（254/255，含空位）+ 全部已装料位置。"""
    loaded = sync.loaded_spools(snap)
    out = {
        "ok": bool(snap.get("ok")),
        "online": bool(snap.get("online")),
        "state": snap.get("state"),
        "state_text": snap.get("state_text"),
        "nozzles": snap.get("nozzles") or [],
        "nozzle_units": snap.get("nozzle_units") or [],
        "nozzle_summary": snap.get("nozzle_summary") or "",
        "ams": [_spool_row(t) for t in (snap.get("trays") or []) if t.get("loaded")],
        "external": [_spool_row(t) for t in (snap.get("external") or [])],
        "loaded": [_spool_row(t) for t in loaded],
    }
    if not snap.get("ok") and snap.get("reason"):
        out["reason"] = snap.get("reason")
    return out


def t_status(cfg: dict, args: dict) -> dict:
    a: dict = {"format": "json"}
    if args.get("printer"):
        a["printer"] = args["printer"]
    if args.get("detailed"):
        a["detailed"] = True
    out = _engine_call(cfg, "get_status", a)
    if isinstance(out, dict) and "__content__" not in out:
        key = str(args.get("printer") or cfg.get("default_printer") or "")
        raw = sync._parse_status_text(out.get("text") or "")
        snap = None
        if isinstance(raw, dict):
            snap = sync.parse_status(raw, printer_key=key, engine_printer=key, model=_printer_model(cfg, args.get("printer")))
        elif out.get("ok") and key in (cfg.get("printers") or {}):
            snap = sync.fetch_snapshot(cfg, key)   # 引擎文本不是单个 JSON（例如多台打印机前缀）→ 单独取一次解析
        if snap is not None:
            try:
                _st, lib = _env(cfg)
                sync.attach_brands(snap, lib, model=_printer_model(cfg, args.get("printer")))
            except Exception:  # noqa: BLE001  预设库不可用时不拦状态查询
                pass
            out["spools"] = _spools_view(snap)
            out["nozzles"] = snap.get("nozzles") or []
            out["nozzle_units"] = snap.get("nozzle_units") or []
            out["nozzle_summary"] = snap.get("nozzle_summary") or ""
            if isinstance(out.get("text"), str):
                out["text"] = sync.correct_engine_nozzle_text(out["text"], snap)
    return _attach_wiki(cfg, out, "status", printer=args.get("printer"))


def _extract_preview_id(out) -> str:
    """从引擎 preflight 返回里取 preview_id（structuredContent 或文本 JSON）。"""
    if not isinstance(out, dict):
        return ""
    st = out.get("structured")
    if isinstance(st, dict):
        for k in ("preview_id", "previewId"):
            if st.get(k):
                return str(st[k])
        echo = st.get("echo") if isinstance(st.get("echo"), dict) else {}
        if echo.get("preview_id"):
            return str(echo["preview_id"])
    txt = str(out.get("text") or "")
    m = re.search(r'"preview_id"\s*:\s*"([^"]+)"', txt)
    if m:
        return m.group(1)
    m = re.search(r"preview_id\s*[:=]\s*([A-Za-z0-9._-]+)", txt)
    return m.group(1) if m else ""


def _job_gcode_file(cfg: dict, job: dict) -> str:
    """从已切片任务记录中取 G-code 路径；preflight 和 print 必须使用同一产物。"""
    rel = ((job.get("artifacts") or {}).get("gcode_3mf") or "")
    if not rel:
        raise ToolError(f"job {job.get('job_id')!r} 缺少 .gcode.3mf 产物记录，无法打印")
    return str(C.jobs_dir(cfg) / job["job_id"] / rel)


def t_preflight(cfg: dict, args: dict) -> dict:
    eng_args = dict(args.get("arguments") or {})
    for k, v in args.items():
        if k in ("job_id", "arguments") or v is None:
            continue
        eng_args.setdefault(k, v)
    material = ""
    if args.get("job_id"):
        job = J.load(cfg, str(args["job_id"]))
        if not job or job.get("status") != "sliced":
            raise ToolError(f"job {args['job_id']!r} 不存在或未切片成功")
        eng_args.setdefault("file", _job_gcode_file(cfg, job))
        # 切片时若已核对出槽位映射，默认带上（多色/指定槽位时不用重复猜）。
        # 外挂料盘（254/255）或映射不止一项时用 ams_mapping；云引擎的 ams_slot 只接受 0–15。
        mapping = ((job.get("report") or {}).get("ams_mapping") or {})
        if mapping and "ams_slot" not in eng_args and "ams_mapping" not in eng_args:
            norm = {str(k): int(v) for k, v in mapping.items()}
            if len(norm) == 1 and norm.get("1") is not None and 0 <= norm["1"] <= 15:
                eng_args["ams_slot"] = norm["1"]
            else:
                eng_args["ams_mapping"] = norm
        names = (job.get("settings") or {}).get("filament_presets") or []
        if names:
            material = str(names[0]).split(" @")[0].split()[-1] if " " in str(names[0]) else ""
    try:
        out = _engine_call(cfg, "preflight_print", eng_args)
    except ToolError as exc:
        msg = str(exc)
        ext_used = any(sync.is_external(v) for v in (eng_args.get("ams_mapping") or {}).values()) \
            if isinstance(eng_args.get("ams_mapping"), dict) else False
        if ext_used and ("external" in msg.lower() or "外挂" in msg):
            raise ToolError(
                msg + "\n提示：云引擎 preflight 只从状态里的 vir_slot 读外挂料盘（X/H/P2 系列）；"
                      "如果这台机器只在 vt_tray 上报外挂料盘（A1/P1 等），引擎会误判为外挂没装料。"
                      "bambu_status 的 spools.external 能看到本工具解析到的外挂料盘；"
                      "这种情况可先用 AMS 槽位打印，或改用 bambu_engine_call 走引擎原生命令。") from exc
        raise
    pv = _extract_preview_id(out)
    if pv:
        if isinstance(out, dict) and "__content__" not in out:
            out.setdefault("preview_id", pv)
        # 落盘到 job.json：后续 bambu_print 即使没显式带 preview_id 也能取回，并按 preflight 的槽位映射起打
        if args.get("job_id"):
            job = J.load(cfg, str(args["job_id"]))
            if job:
                job.setdefault("print", {})["preflight"] = {
                    "preview_id": pv, "at": sync.now_text(),
                    "ams_slot": eng_args.get("ams_slot"),
                    "ams_mapping": eng_args.get("ams_mapping"),
                    "file": eng_args.get("file"),
                }
                J.save(cfg, job)
    return _attach_wiki(cfg, out, "preflight", printer=args.get("printer") or eng_args.get("printer"), material=material)


def _confirm_action(cfg: dict, args: dict, tool: str, wiki_action: str = "") -> dict:
    _need_confirm(args)
    eng_args = dict(args.get("arguments") or {})
    for k, v in args.items():
        if k in ("confirm", "arguments", "preview_id", "job_id") or v is None:
            continue
        eng_args.setdefault(k, v)
    if args.get("preview_id"):
        eng_args["preview_id"] = args["preview_id"]
    out = _engine_call(cfg, tool, eng_args)
    return _attach_wiki(cfg, out, wiki_action, printer=eng_args.get("printer")) if wiki_action else out


def _is_preview_error(msg: str) -> bool:
    low = str(msg or "").lower()
    return any(w in low for w in ("preview", "预览")) and any(
        w in low for w in ("not found", "expired", "invalid", "unknown", "找不到", "过期", "无效", "失效"))


_PREVIEW_HINT = ("\n提示：preview_id 只在一次 preflight_print 之后有效（由常驻引擎进程保存）。"
                 "请立刻重新调用 bambu_preflight_print(job_id=...) 拿新的 preview_id，"
                 "紧接着 bambu_print(preview_id=..., confirm=true)，中间不要重启服务或引擎。")


def t_print(cfg: dict, args: dict) -> dict:
    a = dict(args)
    # 无论 preview_id 是显式传入还是从 job 复用，都必须把同一个 G-code 文件传给引擎。
    # 云引擎 print_file 同时要求 file 与 preview_id；只传 preview_id 会报 file=undefined。
    if a.get("job_id"):
        job = J.load(cfg, str(a["job_id"]))
        if not job or job.get("status") != "sliced":
            raise ToolError(f"job {a['job_id']!r} 不存在或未切片成功")
        eng_args = dict(a.get("arguments") or {})
        eng_args.setdefault("file", _job_gcode_file(cfg, job))
        a["arguments"] = eng_args
        # 没显式给 preview_id 时，复用该任务上次 preflight 的 preview_id 与槽位映射。
        if not a.get("preview_id"):
            pf = (job.get("print") or {}).get("preflight") or {}
            if pf.get("preview_id"):
                a["preview_id"] = pf["preview_id"]
                for k in ("ams_slot", "ams_mapping"):
                    if a.get(k) is None and pf.get(k) is not None:
                        a[k] = pf[k]
    if not a.get("preview_id") and not (a.get("arguments") or {}).get("preview_id"):
        raise ToolError("缺少 preview_id：先调用 bambu_preflight_print(job_id=...) 拿 preview_id，"
                        "再立刻调用 bambu_print(job_id=..., preview_id=..., confirm=true)（引擎的 preview_id 只存在于"
                        "同一个引擎进程内，中间不要重启服务）。")
    try:
        out = _confirm_action(cfg, a, "print_file", "print")
    except ToolError as exc:
        if _is_preview_error(str(exc)):
            raise ToolError(str(exc) + _PREVIEW_HINT) from exc
        raise
    # 引擎把「preview_id 无效/过期」作为 isError 结果返回（而不是抛错）时，同样补上处理提示
    if isinstance(out, dict) and out.get("ok") is False and _is_preview_error(out.get("text") or ""):
        raise ToolError(str(out.get("text") or "") + _PREVIEW_HINT)
    return out


def t_pause(cfg: dict, args: dict) -> dict:
    return _confirm_action(cfg, args, "pause_print", "control")


def t_resume(cfg: dict, args: dict) -> dict:
    return _confirm_action(cfg, args, "resume_print", "control")


def t_stop(cfg: dict, args: dict) -> dict:
    return _confirm_action(cfg, args, "stop_print", "control")


def t_engine_tools(cfg: dict, args: dict) -> dict:
    try:
        tools = _engine(cfg).list_tools()
    except cloud.EngineError as exc:
        raise ToolError(str(exc)) from exc
    out = []
    for t in tools:
        desc = str(t.get("description") or "")
        out.append({"name": t.get("name"), "description": desc if len(desc) <= 600 else desc[:600] + "…",
                    "inputSchema": t.get("inputSchema")})
    return {"count": len(out), "tools": out}


def t_engine_call(cfg: dict, args: dict) -> dict:
    tool = str(args.get("tool") or "").strip()
    if not tool:
        raise ToolError("缺少 tool（先用 bambu_engine_tools 看有哪些）")
    if tool in cloud.DANGEROUS_TOOLS and args.get("confirm") is not True:
        raise ToolError(f"{tool} 是打印机控制/不可逆动作，必须显式传 confirm=true 才会执行。")
    eng_args = args.get("arguments") or {}
    out = _engine_call(cfg, tool, eng_args)
    if tool == "get_status" and isinstance(out, dict) and "__content__" not in out:
        txt = str(out.get("text") or "")
        if "**Nozzles:**" in txt:
            key = str((eng_args or {}).get("printer") or cfg.get("default_printer") or "")
            try:
                snap = sync.fetch_snapshot(cfg, key)
            except Exception:  # noqa: BLE001
                snap = None
            if snap and snap.get("ok"):
                try:
                    _st, lib = _env(cfg)
                    sync.attach_brands(snap, lib, model=_printer_model(cfg, key))
                except Exception:  # noqa: BLE001
                    pass
                out["text"] = sync.correct_engine_nozzle_text(txt, snap)
                out["nozzle_units"] = snap.get("nozzle_units") or []
                out["nozzle_summary"] = snap.get("nozzle_summary") or ""
    action = _ENGINE_WIKI_ACTION.get(tool, "")
    if action:
        _attach_wiki(cfg, out, action, printer=eng_args.get("printer") if isinstance(eng_args, dict) else None)
    return out


def t_wiki_search(cfg: dict, args: dict) -> dict:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("缺少 query（要搜的关键词，如 'X2D 首次打印' 或 'PLA 打印指南'）")
    try:
        limit = max(1, min(int(args.get("limit") or 6), 15))
    except (TypeError, ValueError):
        limit = 6
    return WK.search(cfg, query, lang=args.get("lang"), limit=limit)


def t_wiki_read(cfg: dict, args: dict) -> dict:
    target = str(args.get("path_or_url") or "").strip()
    if not target:
        raise ToolError("缺少 path_or_url（wiki 相对路径如 x2d/manual/first-print，或 https://wiki.bambulab.com/... 链接）")
    try:
        max_chars = max(500, min(int(args.get("max_chars") or 8000), 40000))
    except (TypeError, ValueError):
        max_chars = 8000
    return WK.read_page(cfg, target, lang=args.get("lang"), max_chars=max_chars)


# --------------------------------------------------------------------------- #
# 工具清单
# --------------------------------------------------------------------------- #

def _schema(props: dict | None = None, required: list[str] | None = None, extra: bool = False) -> dict:
    s: dict = {"type": "object", "properties": props or {}}
    if required:
        s["required"] = required
    if extra:
        s["additionalProperties"] = True
    return s


P = lambda t, d="", **kw: {"type": t, "description": d, **kw}  # noqa: E731

TOOLS: list[dict] = [
    {"name": "bambu_doctor", "handler": t_doctor, "inputSchema": _schema(),
     "description": "环境自检：Bambu Studio 定位、预设、xvfb、云引擎、云电脑配置。任何调用失败先跑它。"},
    {"name": "bambu_printers", "handler": t_printers, "inputSchema": _schema(),
     "description": "列出已配置的打印机（key、型号、默认工艺/耗材预设）。可选的 printer key 通常是 x2d / a1。"},
    {"name": "bambu_list_presets", "handler": t_list_presets, "inputSchema": _schema({
        "printer": P("string", "按打印机过滤（x2d / a1）"),
        "kind": P("string", "machine / process / filament，默认 process", enum=["machine", "process", "filament"]),
        "query": P("string", "名称关键词，如 '0.16' 或 'PLA'")}),
     "description": "列出本机 Bambu Studio 的切片预设（系统自带 + 用户自建预设，如“大简 PETG HF @Bambu Lab X2D 0.4 nozzle”），用于给 bambu_slice 的 process / filaments 参数挑名字。返回 presets（按 query 过滤，含系统+用户）与 user_presets（全部用户自建预设，不受 query 过滤）、user_dirs（扫描到的用户预设目录）。"},
    {"name": "bambu_upload_model", "handler": t_upload_model, "inputSchema": _schema({
        "filename": P("string", "文件名（带扩展名，.stl/.3mf/.step/.obj）"),
        "content_base64": P("string", "文件内容的 base64")}, ["filename", "content_base64"]),
     "description": "把模型文件上传到云电脑的待切片目录，返回云电脑上的 path。适合 Muse 只能拿到文件内容时。"},
    {"name": "bambu_slice", "handler": t_slice, "inputSchema": _schema({
        "model_path": P("string", "云电脑上的模型路径（bambu_upload_model 的返回值，或本来就放在云电脑上的文件）"),
        "model_base64": P("string", "模型内容 base64（与 filename 同传，免 upload 一步到位）"),
        "filename": P("string", "配合 model_base64 的文件名"),
        "printer": P("string", "打印机 key：x2d / a1，默认用配置的 default_printer"),
        "process": P("string", "工艺预设名，默认用该打印机的默认工艺；先用 bambu_list_presets 查"),
        "filaments": P("array", "耗材预设名列表（第 1 项=1 号槽），默认用打印机默认耗材", items={"type": "string"}),
        "plate": P("integer", "要切的盘号，默认 1"),
        "arrange": P("boolean", "自动排盘，默认 true"),
        "orient": P("boolean", "自动定向，默认 false（保持模型原朝向）"),
        "overrides": P("object", "工艺参数覆盖，如 {\"sparse_infill_density\":\"15%\",\"enable_support\":true}"),
        "ams_slot": P("integer", "指定耗材 1 用哪个槽位：0=A1…15=D4（AMS），或 254（单喷嘴机型外挂 / 双喷嘴左外挂）/ 255（双喷嘴右外挂）；不传则按打印机实测（AMS + 外挂料盘）自动匹配"),
        "ams_mapping": P("object", "多色：指定每个耗材（1 基）用哪个槽位，如 {\"1\":0,\"2\":3}；外挂料盘填 254/255"),
        "auto_fix": P("boolean", "允许自动修正（按打印机实际材料切换耗材预设、越界时自动排盘重切），默认 true"),
        "sync": P("boolean", "切片前先同步打印机状态并核对 AMS / 外挂料盘耗材与喷嘴，默认 true"),
        "wiki": P("boolean", "切片后实时查一遍拓竹 Wiki 并附在卡片里，默认 true")}),
     "description": "完整切片流程：同步打印机实时状态核对耗材（AMS 槽位 + 外挂料盘 254/255 都参与；按槽位上报的 filament_id 核对品牌/型号，不一致时 auto_fix 自动换成同型号预设，如“大简 PETG HF”；本机没有该型号预设时退回按材料/子类型选并给警告）与喷嘴（不一致且可自动修正会记录并在返回里说明，在线但对不上会拒绝切片）→ Bambu Studio 无头切片 → 自动检查（越界/空盘/悬垂无支撑/切片器警告，可修正自动重切）→ 生成预览图与 HTML 检查卡片并实时查 Wiki。返回结构化检查报告、changes（改了什么）、warnings/errors、ams_mapping（槽位 0–15 或外挂 254/255）、预览图（PNG）与卡片路径。只切片，不碰打印机。"},
    {"name": "bambu_jobs", "handler": t_jobs, "inputSchema": _schema({
        "limit": P("integer", "最多返回条数，默认 20")}),
     "description": "列出最近的切片/打印任务。"},
    {"name": "bambu_job", "handler": t_job, "inputSchema": _schema({
        "job_id": P("string", "任务 id")}, ["job_id"]),
     "description": "查看单个任务的完整记录（输入、预设、统计、产物路径）。"},
    {"name": "bambu_status", "handler": t_status, "inputSchema": _schema({
        "printer": P("string", "引擎里的打印机标识（add_printer 时的 id）；只有一台时可省略"),
        "detailed": P("boolean", "让打印机重新推送一次完整状态（较慢但更新，默认用缓存)")}),
     "description": "实时打印状态：进度、层、剩余时间、喷嘴/热床温度、AMS 与外挂料盘耗材、错误码（走云引擎 get_status，format=json）。返回的 spools 字段已解析好：ams=已装料的 AMS 槽位、external=外挂料盘（slot 254/255，含空位）、loaded=打印机上所有装料位置（AMS+外挂）；每个位置带 brand（品牌名，如“大简”）、brand_preset（反查到的预设名）、brand_note（查不到品牌时的原因说明）。nozzle_units / nozzle_summary 是按打印机实际左右校正的喷嘴信息（extruder 1=左主喷嘴、2=右辅助喷嘴，side_label 为中文标签）；喷嘴左右以它为准，不要用引擎 markdown 里的 Right/Left extruder 标签。自动附带对应机型的 wiki 排查页。"},
    {"name": "bambu_preflight_print", "handler": t_preflight, "inputSchema": _schema({
        "job_id": P("string", "把该任务的 .gcode.3mf 作为待打印文件传给引擎"),
        "printer": P("string", "打印机标识"),
        "arguments": P("object", "原样透传给引擎 preflight_print 的参数（参数名以 bambu_engine_tools 为准）")}, extra=True),
     "description": "打印前检查（耗材匹配、槽位、用量），返回一次性 preview_id；不上传、不起打。传 job_id 时会自动带上切片时核对出的槽位映射：AMS 单槽用 ams_slot，多色或外挂料盘（254/255）用 ams_mapping（引擎的 ams_slot 不接受外挂）；preview_id 会同时记到 job.json 里。引擎会话常驻，随后单独调 bambu_print 仍能识别这个 preview_id；附带 wiki 提醒。"},
    {"name": "bambu_print", "handler": t_print, "inputSchema": _schema({
        "confirm": P("boolean", "必须显式 true 才会起打"),
        "preview_id": P("string", "bambu_preflight_print 返回的 preview_id（必须与 preflight 在同一次服务运行内；不传但传了 job_id 时用该 job 上次 preflight 的结果）"),
        "job_id": P("string", "切片任务 id（可选；自动带上该 job 的 .gcode.3mf；未传 preview_id 时复用上次 preflight 的 preview_id 与槽位映射）"),
        "printer": P("string", "打印机标识（可选）"),
        "plate": P("integer", "盘号（可选）"),
        "ams_slot": P("integer", "单色：AMS 槽位 0=A1 … 15=D4；外挂料盘不能用 ams_slot，请改用 ams_mapping {\"1\":254/255}"),
        "ams_mapping": P("object", "槽位映射 {项目耗材编号: 槽位}，必须与 preflight 一致；AMS 用 0–15，外挂料盘用 254（单喷嘴/左）或 255（右）"),
        "arguments": P("object", "其它透传给引擎 print_file 的参数")}, ["confirm"]),
     "description": "通过拓竹云起打已 preflight 的切片文件（走引擎 print_file）。必须 confirm=true。推荐同时传 job_id 与 preview_id：job_id 自动提供 .gcode.3mf 路径，避免引擎缺少必填 file 参数。preview_id 来自 bambu_preflight_print（同一个常驻引擎进程内有效；也可只传 job_id 复用该任务上次 preflight）。返回 print_outcome，并附带起打前该看的 wiki 提醒。"},
    {"name": "bambu_pause", "handler": t_pause, "inputSchema": _schema({
        "confirm": P("boolean", "必须显式 true"), "printer": P("string", "打印机标识"),
        "arguments": P("object", "透传参数")}, ["confirm"]),
     "description": "暂停当前打印（云引擎 pause_print）。必须 confirm=true。云模式下暂停/恢复/停止依赖引擎的签名设置。"},
    {"name": "bambu_resume", "handler": t_resume, "inputSchema": _schema({
        "confirm": P("boolean", "必须显式 true"), "printer": P("string", "打印机标识"),
        "arguments": P("object", "透传参数")}, ["confirm"]),
     "description": "继续当前打印（云引擎 resume_print）。必须 confirm=true。"},
    {"name": "bambu_stop", "handler": t_stop, "inputSchema": _schema({
        "confirm": P("boolean", "必须显式 true"), "printer": P("string", "打印机标识"),
        "arguments": P("object", "透传参数")}, ["confirm"]),
     "description": "停止/取消当前打印（云引擎 stop_print）。必须 confirm=true且先向用户确认。"},
    {"name": "bambu_engine_tools", "handler": t_engine_tools, "inputSchema": _schema(),
     "description": "列出云引擎（bambu-cloud-mcp）暴露的全部工具及其参数，用于取消歧义、走引擎原生流程（slice_for_print / preflight_print / print_file / camera_snapshot 等）。"},
    {"name": "bambu_engine_call", "handler": t_engine_call, "inputSchema": _schema({
        "tool": P("string", "引擎工具名"),
        "arguments": P("object", "引擎工具参数（照抄 bambu_engine_tools 的 inputSchema）"),
        "confirm": P("boolean", "调用 print_file/pause_print/resume_print/stop_print 等控制类工具时必须 true")}, ["tool"]),
     "description": "直接调用云引擎的任意工具（高级/兜底用）。控制类工具必须 confirm=true。起打/预检/状态/控制类工具会自动附带 wiki 建议。"},
    {"name": "bambu_wiki_search", "handler": t_wiki_search, "inputSchema": _schema({
        "query": P("string", "搜索关键词（中英文都行），如 'X2D 首次打印'、'PLA 打印指南'、'AMS 换料'"),
        "lang": P("string", "优先语言：zh（默认）/ en", enum=["zh", "en"]),
        "limit": P("integer", "最多返回条数，默认 6")}, ["query"]),
     "description": "搜索拓竹官方 Wiki（wiki.bambulab.com），实时返回标题、链接、摘要。用来回答打印设置、耗材、故障等问题。"},
    {"name": "bambu_wiki_read", "handler": t_wiki_read, "inputSchema": _schema({
        "path_or_url": P("string", "wiki 相对路径（如 x2d/manual/first-print）或完整 https://wiki.bambulab.com/... 链接"),
        "lang": P("string", "相对路径没带语言时用：zh（默认）/ en", enum=["zh", "en"]),
        "max_chars": P("integer", "正文最多返回多少字符，默认 8000")}, ["path_or_url"]),
     "description": "读取一篇拓竹 Wiki 文章的正文（纯文本，带本地缓存）。配合 bambu_wiki_search 使用。"},
]
TOOL_INDEX = {t["name"]: t for t in TOOLS}


def _public_tools() -> list[dict]:
    return [{"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]} for t in TOOLS]


# --------------------------------------------------------------------------- #
# JSON-RPC 分发
# --------------------------------------------------------------------------- #

def _log_line(msg: str) -> None:
    try:
        p = C.log_dir() / "mcp.log"
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def _content_payload(val) -> dict:
    if isinstance(val, dict) and "__content__" in val:
        out = {"content": val["__content__"], "isError": bool(val.get("isError"))}
        if val.get("structured") is not None:
            out["structuredContent"] = val["structured"]
        return out
    text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False, indent=1, default=str)
    payload: dict = {"content": [{"type": "text", "text": text}], "isError": False}
    if isinstance(val, dict):
        payload["structuredContent"] = val
    return payload


def handle_jsonrpc(cfg: dict, msg: dict) -> dict | None:
    """处理单条 JSON-RPC 消息；通知返回 None。"""
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}
    is_notification = "id" not in msg or rid is None

    if method == "initialize":
        req_ver = params.get("protocolVersion")
        ver = req_ver if req_ver in SUPPORTED_PROTOCOLS else "2025-06-18"
        return {"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": ver,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "bambu-muse", "title": "Bambu Muse", "version": __version__},
            "instructions": INSTRUCTIONS,
        }}
    if is_notification:
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": _public_tools()}}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        tool = TOOL_INDEX.get(name)
        if not tool:
            return {"jsonrpc": "2.0", "id": rid, "result": {
                "content": [{"type": "text", "text": f"未知工具：{name}。可用：{', '.join(TOOL_INDEX)}"}], "isError": True}}
        t0 = time.time()
        try:
            if not isinstance(arguments, dict):
                raise ToolError("arguments 必须是对象")
            val = tool["handler"](cfg, arguments)
            ok = True
            payload = _content_payload(val)
        except ToolError as exc:
            ok = False
            payload = {"content": [{"type": "text", "text": f"错误：{exc}"}], "isError": True}
        except Exception as exc:  # noqa: BLE001
            ok = False
            _log_line(f"EXC {name}: {traceback.format_exc(limit=6)}")
            payload = {"content": [{"type": "text", "text": f"内部错误：{type(exc).__name__}: {exc}"}], "isError": True}
        _log_line(f"CALL {name} ok={ok} {round(time.time() - t0, 1)}s args={json.dumps(arguments, ensure_ascii=False)[:200]}")
        return {"jsonrpc": "2.0", "id": rid, "result": payload}
    if method in ("resources/list", "prompts/list"):
        key = "resources" if method.startswith("resources") else "prompts"
        return {"jsonrpc": "2.0", "id": rid, "result": {key: []}}
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


# --------------------------------------------------------------------------- #
# HTTP 层
# --------------------------------------------------------------------------- #

class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"bambu-muse/{__version__}"
    cfg: dict = {}
    quiet: bool = False

    def log_message(self, fmt, *args):  # noqa: A003
        if not self.quiet:
            _log_line(f"HTTP {self.address_string()} {fmt % args}")

    def _send_json(self, code: int, obj=None, headers: dict | None = None, raw: bytes | None = None) -> None:
        body = raw if raw is not None else (json.dumps(obj, ensure_ascii=False).encode("utf-8") if obj is not None else b"")
        self.send_response(code)
        if obj is not None or raw is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _authorized(self) -> bool:
        token = str((self.cfg.get("server") or {}).get("token") or "")
        hdr = self.headers.get("Authorization") or ""
        if hdr.lower().startswith("bearer "):
            got = hdr[7:].strip()
            return bool(token) and _consteq(got, token)
        return False

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        if path == "/healthz":
            return self._send_json(200, {"ok": True, "name": "bambu-muse", "version": __version__})
        if path in ("/mcp", "/mcp/"):
            return self._send_json(405, {"error": "本服务不提供 SSE 流，请用 POST /mcp"}, headers={"Allow": "POST, DELETE"})
        return self._send_json(404, {"error": "not found"})

    def do_DELETE(self):  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/mcp", "/mcp/"):
            if not self._authorized():
                return self._send_json(401, {"error": "unauthorized"}, headers={"WWW-Authenticate": "Bearer"})
            return self._send_json(200, {})
        return self._send_json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        if path not in ("/mcp", "/mcp/"):
            return self._send_json(404, {"error": "not found"})
        if not self._authorized():
            return self._send_json(401, {"error": "unauthorized"}, headers={"WWW-Authenticate": "Bearer"})

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return self._send_json(400, {"jsonrpc": "2.0", "id": None,
                                         "error": {"code": -32600, "message": "empty body"}})
        if length > MAX_BODY:
            return self._send_json(413, {"error": "payload too large"})
        body = self.rfile.read(length)
        try:
            msg = json.loads(body.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return self._send_json(400, {"jsonrpc": "2.0", "id": None,
                                         "error": {"code": -32700, "message": "parse error"}})

        if isinstance(msg, list):  # 兼容批量（2025-03-26 及更早）
            out = [r for r in (handle_jsonrpc(self.cfg, m) for m in msg if isinstance(m, dict)) if r is not None]
            if not out:
                return self._send_json(202, None, raw=b"")
            return self._send_json(200, out)
        if not isinstance(msg, dict):
            return self._send_json(400, {"jsonrpc": "2.0", "id": None,
                                         "error": {"code": -32600, "message": "invalid request"}})
        resp = handle_jsonrpc(self.cfg, msg)
        if resp is None:
            return self._send_json(202, None, raw=b"")
        return self._send_json(200, resp)


def _consteq(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(cfg: dict, host: str | None = None, port: int | None = None, quiet: bool = False) -> _Server:
    scfg = cfg.get("server") or {}
    h = host or scfg.get("host") or "0.0.0.0"
    p = int(port if port is not None else (scfg.get("port") or 8787))
    handler = type("BoundHandler", (_Handler,), {"cfg": cfg, "quiet": quiet})
    return _Server((h, p), handler)


def serve(cfg: dict, host: str | None = None, port: int | None = None) -> None:
    scfg = cfg.get("server") or {}
    h = host or scfg.get("host") or "0.0.0.0"
    p = int(port if port is not None else (scfg.get("port") or 8787))
    srv = make_server(cfg, h, p)
    _log_line(f"serve on http://{h}:{p}/mcp")
    print(f"bambu-muse MCP 已启动：http://{h}:{p}/mcp  （健康检查 /healthz）")
    print(f"令牌：见 {C.config_path()} 的 server.token（或用环境变量 BAMBU_MUSE_TOKEN）")
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，停止服务。")
    finally:
        srv.server_close()
