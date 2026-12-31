"""一次切片的完整编排：

  同步打印机状态 → 核对 AMS 耗材 / 喷嘴（不一致时能自动改就改并记录）
  → 切片 → 审查（越界/空盘/悬垂/警告…）→ 可自动修正的重切一次
  → 取预览图 → 实时查一遍拓竹 Wiki → 生成自包含 HTML 卡片 → 落盘 job.json

对外的入口是 slice_with_review()；result_view() 给出 MCP / CLI 用的精简视图。
"""
from __future__ import annotations

import time
from pathlib import Path

from . import card
from . import config as C
from . import jobs as jobs_mod
from . import review
from . import slicer as S
from . import sync
from . import wiki
from .presets import PresetError, PresetLibrary
from .studio import locate


def _filament_type(fil_cfg: dict) -> str:
    raw = fil_cfg.get("filament_type")
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else ""
    return str(raw or "").strip()


def _next_step_text(job: dict) -> str:
    rep = job.get("report") or {}
    status = rep.get("status")
    mapping = rep.get("ams_mapping") or {}
    map_hint = ("；AMS 槽位映射 ams_mapping=" + str(mapping) if mapping else "")
    if status == "error":
        return ("切片已生成文件，但审查发现无法自动修正的错误：先向用户说明 report.review.errors 里的问题与建议，"
                "不要起打；修好模型/参数后重新调用 bambu_slice。")
    return ("把预览图和卡片（abs_card_html）交给用户检查确认：说明预计时间、耗材、自动修正（changes）与警告（warnings）。"
            "用户确认后先调 bambu_preflight_print(job_id=..., plate=...) 拿 preview_id"
            + map_hint + "，再调 bambu_print(preview_id=..., confirm=true) 才会真正起打。")


def slice_with_review(
    cfg: dict,
    *,
    model_path: str | Path,
    printer: str | None = None,
    process: str | None = None,
    filaments: list[str] | None = None,
    plate: int = 1,
    arrange: bool = True,
    orient: bool = False,
    overrides: dict | None = None,
    auto_fix: bool = True,
    sync_enabled: bool = True,
    wiki_enabled: bool = True,
    ams_slot: int | None = None,
    ams_mapping: dict | None = None,
) -> dict:
    """切片 + 同步核对 + 审查 + 预览图 + Wiki + 卡片；返回最终 job（已落盘）。"""
    printer_key = printer or cfg.get("default_printer") or "x2d"
    printers = cfg.get("printers") or {}
    if printer_key not in printers:
        raise S.SliceError(f"未知打印机：{printer_key}（配置里有：{', '.join(printers)}）")
    pconf = printers[printer_key]
    src = Path(model_path).expanduser()
    if not src.is_file():
        raise S.SliceError(f"模型文件不存在：{src}")

    studio, lib = S.load_env(cfg)
    machine_name = S._resolve_name(lib, "machine", pconf["machine_preset"])
    process_name = S._resolve_name(lib, "process", process or pconf["process_preset"])
    fil_names = [S._resolve_name(lib, "filament", f) for f in (filaments or [pconf["filament_preset"]])]
    # 打印机实际用的热床板类型（config: printers.<key>.plate_type）→ curr_bed_type
    eff_overrides: dict = dict(overrides or {})
    plate_type = str(pconf.get("plate_type") or "").strip()
    if plate_type and "curr_bed_type" not in eff_overrides:
        eff_overrides["curr_bed_type"] = plate_type
    machine_cfg = lib.resolve("machine", machine_name)
    process_cfg = S._apply_overrides(lib.resolve("process", process_name), eff_overrides)
    fil_cfgs = [lib.resolve("filament", f) for f in fil_names]

    changes: list[dict] = []
    sync_warn_findings: list[dict] = []
    sync_report: dict
    ams_map: dict = {}

    # ------------------------------------------------------------------ #
    # 1) 同步打印机状态并核对耗材 / 喷嘴
    # ------------------------------------------------------------------ #
    if not sync_enabled:
        sync_report = {"skipped": True, "reason": "本次调用关闭了打印机同步（sync=false）"}
    else:
        snap = sync.fetch_snapshot(cfg, printer_key)
        if snap.get("ok") and snap.get("online"):
            comp = sync.compare(snap, fil_names=fil_names, fil_cfgs=fil_cfgs, machine_cfg=machine_cfg,
                                ams_slot=ams_slot, ams_mapping=ams_mapping)
            # 能自动修正的：AMS 上只有一种材料、且有对应预设 → 换耗材预设后重新核对
            if comp.get("mismatches") and auto_fix:
                switched = False
                new_names = list(fil_names)
                new_cfgs = list(fil_cfgs)
                loaded = [t for t in (snap.get("trays") or []) if t.get("loaded")]
                mats = sorted({t["material"] for t in loaded if t.get("material")})
                for mm in comp["mismatches"]:
                    if mm.get("kind") != "filament_missing":
                        continue
                    i = int(mm.get("filament") or 0)
                    if not (1 <= i <= len(new_names)) or len(mats) != 1:
                        continue
                    new_name = sync.find_preset_for_material(lib, pconf, mats[0])
                    if not new_name or new_name == new_names[i - 1]:
                        continue
                    old_name = new_names[i - 1]
                    tray = next((t for t in loaded if t.get("material") == mats[0]), {})
                    new_names[i - 1] = new_name
                    new_cfgs[i - 1] = lib.resolve("filament", new_name)
                    want_mat = _filament_type(fil_cfgs[i - 1]) or "?"
                    changes.append({
                        "kind": "filament_auto_switch", "filament": i,
                        "title": f"耗材 {i} 预设已按打印机 AMS 实际材料切换",
                        "from": old_name, "to": new_name,
                        "why": (f"切片原本要 {want_mat}（{old_name}），但打印机 AMS 上装的是 {mats[0]}"
                                f"（{tray.get('label', '?')}"
                                + (f" {tray.get('subtype')}" if tray.get("subtype") else "") + "），"
                                f"已自动换成匹配的预设；想打 {want_mat} 请先在 AMS 里装好 {want_mat}。"),
                    })
                    switched = True
                if switched:
                    fil_names, fil_cfgs = new_names, new_cfgs
                    comp = sync.compare(snap, fil_names=fil_names, fil_cfgs=fil_cfgs, machine_cfg=machine_cfg,
                                        ams_slot=ams_slot, ams_mapping=ams_mapping)
            ams_map = comp.get("ams_mapping") or {}
            sync_report = sync.summarize_for_job(snap, comp)
            for w in comp.get("warnings") or []:
                sync_warn_findings.append({
                    "id": w.get("kind") or "sync_warning", "title": w.get("title") or "同步提示",
                    "detail": w.get("detail") or "", "source": "sync"})
            if comp.get("mismatches"):
                lines = "\n".join(f"- {m.get('title')}：{m.get('detail')}" for m in comp["mismatches"])
                raise S.SliceError(
                    "打印机同步核对未通过，没有开始切片：\n" + lines +
                    "\n处理建议：按打印机上实际装的耗材调整 filaments 预设（或先在 AMS 里装好对应耗材）；"
                    "多槽位可用 ams_slot / ams_mapping 指定；确实不想核对可传 sync=false。")
        else:
            sync_report = sync.summarize_for_job(snap, {})
            sync_warn_findings.append({
                "id": "sync_skipped", "title": "未能同步打印机状态",
                "detail": (sync_report.get("reason") or "没有取到打印机状态") +
                          "。本次切片没有和打印机上的 AMS / 喷嘴核对，起打前请自行确认。",
                "source": "sync"})

    # ------------------------------------------------------------------ #
    # 2) 切片（失败直接抛 SliceError）
    # ------------------------------------------------------------------ #
    arr = bool(arrange)
    attempts: list[dict] = []
    job: dict = {}
    rev: dict = {}
    jdir: Path = C.jobs_dir(cfg)
    prev_job_id: str | None = None
    for _round in (1, 2):
        job = S.slice_model(cfg, model_path=src, printer=printer_key, process=process_name,
                            filaments=fil_names, plate=int(plate), arrange=arr, orient=bool(orient),
                            overrides=eff_overrides or None, job_prefix="slice")
        jdir = jobs_mod.job_dir(cfg, job["job_id"])
        if prev_job_id:
            old = jobs_mod.load(cfg, prev_job_id)
            if old:
                old["status"] = "superseded"
                old["superseded_by"] = job["job_id"]
                jobs_mod.save(cfg, old)
        rev = review.inspect(job, jdir, machine_cfg=machine_cfg, process_cfg=process_cfg, model_path=src)
        attempts.append({
            "job_id": job["job_id"], "arrange": arr, "review_ok": bool(rev["ok"]),
            "errors": [e.get("id") for e in rev["errors"]],
            "warnings": [w.get("id") for w in rev["warnings"]],
        })
        if auto_fix and not rev["ok"] and not arr and any(e.get("id") == "outside_bed" for e in rev["errors"]):
            changes.append({
                "kind": "reslice_arrange", "title": "已开启自动排盘并重新切片",
                "from": "arrange=false", "to": "arrange=true",
                "why": "这一轮切片有模型超出可打印区域；重新排盘后再切一次并重新检查。",
            })
            prev_job_id = job["job_id"]
            arr = True
            continue
        break

    # ------------------------------------------------------------------ #
    # 3) 预览图 + Wiki + 卡片
    # ------------------------------------------------------------------ #
    extra_findings: list[dict] = []
    preview_path = review.extract_preview(jdir / job["artifacts"]["gcode_3mf"], int(plate), jdir)
    if preview_path is None:
        extra_findings.append({"id": "no_preview", "title": "没有取到预览图",
                               "detail": "切片 3mf 里没有盘面缩略图（Metadata/plate_N.png），请人工核对 3mf。", "source": "review"})

    material = _filament_type(fil_cfgs[0]) if fil_cfgs else ""
    if wiki_enabled:
        wk = wiki.advice(cfg, "slice", model=str(pconf.get("model") or ""), material=material)
    else:
        wk = {"ok": False, "action": "slice", "checked_at": sync.now_text(), "queries": [], "pages": [], "tips": [],
              "reason": "本次调用关闭了 Wiki 查询（wiki=false）"}

    all_warnings = list(rev.get("warnings") or []) + sync_warn_findings + extra_findings
    errors = list(rev.get("errors") or [])
    review_view = {"ok": not errors, "errors": errors, "warnings": all_warnings,
                   "checks": rev.get("checks") or [], "stats": rev.get("stats") or {}}
    if errors:
        status, headline = "error", f"发现 {len(errors)} 个无法自动修正的问题，需要先处理"
    elif all_warnings:
        status, headline = "warning", f"有 {len(all_warnings)} 条提醒，请检查后确认"
    else:
        status, headline = "ok", "耗材与打印机一致，切片检查通过"

    report = {
        "generated_at": sync.now_text(),
        "status": status,
        "headline": headline,
        "printer": {"key": printer_key, "label": pconf.get("label") or pconf.get("model") or printer_key,
                    "model": pconf.get("model")},
        "sync": sync_report,
        "changes": changes,
        "review": review_view,
        "wiki": wk,
        "ams_mapping": ams_map or (sync_report.get("ams_mapping") or {}),
        "attempts": attempts,
        "preview": {"file": "preview.png" if preview_path else None},
    }
    job["report"] = report
    job["changes"] = changes
    job["attempts"] = attempts
    if preview_path is not None:
        job["artifacts"]["preview_png"] = "preview.png"
    meta = card.build_card(cfg, job, jdir, process_cfg=process_cfg, machine_cfg=machine_cfg)
    job["artifacts"]["card_html"] = meta["html"]
    report["card"] = meta
    job["report"] = report
    jobs_mod.save(cfg, job)
    return job


def result_view(cfg: dict, job: dict) -> dict:
    """给 MCP / CLI 的返回视图：精简字段 + 卡片路径 + report + 给 Muse 的下一步提示。"""
    jdir = C.jobs_dir(cfg) / str(job.get("job_id") or "")
    out = S.slice_summary(job)
    report = job.get("report") or {}
    out.update({
        "job_dir": str(jdir),
        "abs_gcode_3mf": str(jdir / job["artifacts"]["gcode_3mf"]),
        "abs_card_html": str(jdir / "card.html") if (jdir / "card.html").is_file() else None,
        "abs_preview_png": str(jdir / "preview.png") if (jdir / "preview.png").is_file() else None,
        "report": report,
        "summary_markdown": card.summary_markdown(job),
        "next": _next_step_text(job),
    })
    return out


# 让 CLI 也能在没走 MCP 时拿到切片列表/单任务路径
def enrich_job_view(cfg: dict, job: dict) -> dict:
    jdir = C.jobs_dir(cfg) / str(job.get("job_id") or "")
    out = dict(job)
    if job.get("artifacts", {}).get("gcode_3mf"):
        out["abs_gcode_3mf"] = str(jdir / job["artifacts"]["gcode_3mf"])
    for key, name in (("abs_card_html", "card.html"), ("abs_preview_png", "preview.png")):
        p = jdir / name
        if p.is_file():
            out[key] = str(p)
    return out
