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
from . import preview as previews
from . import review
from . import slicer as S
from . import sync
from .sync import flow_label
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
    mapping = {str(k): int(v) for k, v in (rep.get("ams_mapping") or {}).items()}
    if status == "error":
        return "请向用户说明 report.review.errors 里的问题。修正后重新切片，本次任务不能预检或起打。"
    all_plates = (job.get("settings") or {}).get("plate") == 0
    plate_hint = "全盘统计包含所有盘，须单独确认要打印的盘号。" if all_plates else ""
    options = ", plate=..." if all_plates else ""
    if any(sync.is_external(v) for v in mapping.values()):
        options += f", ams_mapping={mapping}"
    return ("向用户展示预览图和卡片，说明时间、耗材、自动修正与警告。" + plate_hint +
            f"用户确认后调 bambu_preflight_print(job_id=...{options})。"
            "预检成功后再调 bambu_print(job_id=..., preview_id=..., confirm=true)，服务会带入预检选项。"
            "起打超时或结果未知时先用 bambu_status 核实，不要重发。")


def _check_slot_values(ams_slot, ams_mapping, filament_count: int) -> None:
    """显式槽位只能是 AMS 0–15 或外挂料盘 254/255，错了立刻给明确提示。"""
    values = []
    if ams_slot is not None:
        values.append(("ams_slot", ams_slot))
    if ams_mapping is not None:
        if not isinstance(ams_mapping, dict):
            raise S.SliceError("ams_mapping 必须是耗材编号到槽位的映射。")
        valid = {str(i + 1) for i in range(filament_count)}
        for key, value in ams_mapping.items():
            if str(key) not in valid:
                raise S.SliceError(f"ams_mapping[{key}] 的耗材编号无效，应为 1 到 {filament_count}。")
            if str(key) == "1" and ams_slot is not None and str(ams_slot) != str(value):
                raise S.SliceError("ams_slot 与 ams_mapping 为耗材 1 指定了不同槽位。")
            values.append((f"ams_mapping[{key}]", value))
    for where, raw in values:
        if type(raw) is not int and not (isinstance(raw, str) and raw.strip().isdecimal()):
            raise S.SliceError(f"{where}={raw!r} 不是整数槽位号；AMS 用 0–15（0=A1…15=D4），外挂料盘用 254（单喷嘴/左）或 255（双喷嘴右）")
        v = int(raw)
        if 0 <= v <= 15 or v in sync.EXTERNAL_IDS:
            continue
        raise S.SliceError(
            f"{where}={v} 超出范围：AMS 槽位用 0–15（0=A1…15=D4），外挂料盘用 254（单喷嘴机型外挂 / 双喷嘴左）或 255（双喷嘴右）。")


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
    _check_slot_values(ams_slot, ams_mapping, len(filaments) if filaments else 1)
    # 外挂料盘是否参与自动匹配（printers.<key>.external_spool: auto=参与 / off=只用 AMS）
    use_external = str(pconf.get("external_spool", "auto") or "auto").strip().lower() not in (
        "off", "false", "0", "no", "none", "disabled")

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
    switched_unverified_ids: dict[int, str] = {}
    sync_warn_findings: list[dict] = []
    sync_report: dict
    ams_map: dict = {}
    machine_overrides: dict = {}
    eff_machine_cfg = machine_cfg

    def _alignment_change(overrides: dict) -> dict:
        flows = overrides.get("nozzle_volume_type") or []
        names = [f"{'左' if i == 0 else '右'}喷嘴{flow_label(f)}" for i, f in enumerate(flows[:2])]
        ex_txt = "、".join(
            f"耗材 {i}→{'左' if ex == '1' else '右'}喷嘴"
            for i, ex in enumerate(overrides.get("filament_map") or [], start=1))
        parts = []
        if names:
            parts.append("喷嘴流量 " + " / ".join(names))
        if ex_txt:
            parts.append("耗材分配 " + ex_txt)
        to_txt = "；".join(parts) or "与打印机一致"
        which = " / ".join(k for k in ("nozzle_volume_type", "filament_map")
                           if k in overrides) or "机型参数"
        return {
            "kind": "nozzle_align",
            "title": "已按打印机实际喷嘴/挤出机对齐切片设置",
            "from": "机型预设默认喷嘴流量与耗材分配",
            "to": to_txt,
            "why": ("打印机的喷嘴流量或耗材分配与机型预设不一致，可能导致打印暂停（05FE_803C）或无法供料。"
                    f"已把 {which} 写进本次切片，{to_txt}。"),
        }

    # ------------------------------------------------------------------ #
    # 1) 同步打印机状态并核对耗材 / 喷嘴
    # ------------------------------------------------------------------ #
    if not sync_enabled:
        sync_report = {"skipped": True, "reason": "本次调用关闭了打印机同步（sync=false）"}
    else:
        snap = sync.fetch_snapshot(cfg, printer_key)
        if snap.get("ok") and snap.get("online"):
            # 按槽位上报的 filament_id 反查品牌名（大简 / Bambu / Generic…），写进同步结果与卡片
            sync.attach_brands(snap, lib, model=str(pconf.get("model") or ""))
            comp = sync.compare(snap, fil_names=fil_names, fil_cfgs=fil_cfgs, machine_cfg=eff_machine_cfg,
                                ams_slot=ams_slot, ams_mapping=ams_mapping, use_external=use_external)
            # external_spool=off 只影响自动选料。指定槽位时保留全部实测槽位，包括 AMS 的 0 号槽。
            by_slot = {t["slot"]: t for t in sync.loaded_spools(snap)}
            loaded = [t for t in by_slot.values() if use_external or not t.get("external")]
            mats = sorted({t["material"] for t in loaded if t.get("material")})
            for _round in range(2):
                if not (comp.get("mismatches") and auto_fix):
                    break
                changed = False
                # a) 能自动修正的：打印机上只有一种材料（AMS / 外挂料盘合计）、且本机有对应预设 → 换耗材预设
                new_names = list(fil_names)
                new_cfgs = list(fil_cfgs)
                for mm in comp.get("mismatches") or []:
                    kind = mm.get("kind")
                    if kind not in ("filament_missing", "filament_id_mismatch", "material_mismatch"):
                        continue
                    i = int(mm.get("filament") or 0)
                    if not (1 <= i <= len(new_names)):
                        continue
                    if kind == "filament_missing":
                        if len(mats) != 1:
                            continue
                        same = [t for t in loaded if t.get("material") == mats[0]]
                        tray = next((t for t in same if t.get("subtype")), same[0] if same else {})
                        want_mat = mats[0]
                    else:
                        # 显式槽位材料不符 / 型号品牌不符：都以该槽位为准，不换到别的 AMS 槽位。
                        tray = by_slot.get(mm.get("slot"))
                        if not tray:
                            continue
                        same = [tray]
                        want_mat = str(tray.get("material") or "")
                    new_name = sync.find_preset_for_material(
                        lib, pconf, want_mat,
                        subtype_hint=str(tray.get("subtype") or ""), spools=same)
                    if not new_name or new_name == new_names[i - 1]:
                        continue
                    old_name = new_names[i - 1]
                    old_mat = _filament_type(fil_cfgs[i - 1]) or "?"
                    new_names[i - 1] = new_name
                    new_cfgs[i - 1] = lib.resolve("filament", new_name)
                    actual_id = str(tray.get("filament_id") or "").strip().upper()
                    expected_id = str(sync._filament_id(new_cfgs[i - 1]) or "").strip().upper()
                    if kind == "material_mismatch" and actual_id and expected_id != actual_id:
                        switched_unverified_ids[i] = actual_id
                    tmin, tmax = tray.get("temp_min"), tray.get("temp_max")
                    temp_txt = f" {tmin}–{tmax}℃" if isinstance(tmin, int) and isinstance(tmax, int) else ""
                    mat_txt = sync._mat_label(tray.get("material"), tray.get("subtype"))
                    brand = str(tray.get("brand") or "").strip()
                    if brand and brand.lower() not in mat_txt.lower():
                        mat_txt = f"{brand} {mat_txt}"
                    if kind == "material_mismatch":
                        title = f"耗材 {i} 已按指定槽位的实际材料切换预设"
                        why = (f"指定使用 {tray.get('label', '?')}（slot {tray.get('slot')}），"
                               f"切片原本用《{old_name}》（{old_mat}），但该槽位实际装的是 {mat_txt}{temp_txt}；"
                               f"已自动换成匹配预设《{new_name}》，保持槽位 {tray.get('slot')} 不变，不改用其他 AMS 槽位。")
                    elif kind == "filament_missing":
                        title = f"耗材 {i} 预设已按打印机实际耗材切换"
                        why = (f"切片原本要 {old_mat}（{old_name}），但打印机上装的是 {want_mat}"
                               f"（{tray.get('label', '?')} {mat_txt}{temp_txt}），"
                               f"已自动换成匹配的预设（与打印机上设置的耗材参数/品牌对齐）；"
                               f"想打 {old_mat} 请先在 AMS 或外挂料盘上装好 {old_mat}。")
                    else:
                        title = f"耗材 {i} 预设已按打印机槽位的型号/品牌切换"
                        why = (f"切片原本用《{old_name}》（{old_mat}），但 {tray.get('label', '?')} 上报的耗材是 {mat_txt}"
                               f"（filament_id {tray.get('filament_id') or '?'}{temp_txt}）；"
                               f"已自动换成与槽位同型号的预设《{new_name}》。")
                    changes.append({
                        "kind": "filament_auto_switch", "filament": i,
                        "title": title, "from": old_name, "to": new_name, "why": why,
                        "slot": tray.get("slot"), "trigger": kind,
                    })
                    changed = True
                if changed:
                    fil_names, fil_cfgs = new_names, new_cfgs
                # b) 喷嘴流量类型（标准/高流量）或耗材所在喷嘴与切片分配不一致 → 对齐机型配置
                mkinds = {m.get("kind") for m in (comp.get("mismatches") or [])}
                if mkinds & {"nozzle_flow_mismatch", "extruder_mismatch"}:
                    plan = sync.plan_machine_alignment(snap, eff_machine_cfg, comp.get("ams_mapping") or {},
                                                       len(fil_names))
                    if plan.get("overrides"):
                        before = eff_machine_cfg
                        eff_machine_cfg = S._apply_overrides(eff_machine_cfg, plan["overrides"])
                        if eff_machine_cfg != before:
                            machine_overrides.update(plan["overrides"])
                            changed = True
                if not changed:
                    break
                comp = sync.compare(snap, fil_names=fil_names, fil_cfgs=fil_cfgs, machine_cfg=eff_machine_cfg,
                                    ams_slot=ams_slot, ams_mapping=ams_mapping, use_external=use_external)
            # 型号 ID 在本机预设库里找不到对应预设（第三方/自定义耗材，Studio 没装那个预设）：
            # auto_fix 已经按材料/子类型挑了最接近的预设，这时把 filament_id_mismatch 降级为警告，不拦切片
            if auto_fix and comp.get("mismatches"):
                kept: list[dict] = []
                checks = comp.get("filament_checks") or []
                for mm in comp["mismatches"]:
                    if mm.get("kind") == "filament_id_mismatch":
                        found = sync.resolve_filament_brand(lib, mm.get("actual"), model=str(pconf.get("model") or ""))
                        if not found.get("ok"):
                            i = int(mm.get("filament") or 0)
                            ck = checks[i - 1] if 0 < i <= len(checks) else None
                            if ck is not None:
                                ck["filament_id_match"] = None
                                ck["actual_brand_note"] = found.get("reason") or ""
                            sync_warn_findings.append({
                                "id": "filament_id_unverified", "source": "sync", "filament": i,
                                "title": f"耗材 {i} 的品牌/型号无法核对（本机没有对应预设）",
                                "detail": ((found.get("reason") or "本机没有该型号预设") +
                                           f"。槽位上是 {mm.get('actual_brand') or '未知品牌'}（filament_id {mm.get('actual')}）；"
                                           f"已按材料/子类型选预设继续切片，品牌可能不同；"
                                           f"如需严格一致，请在 Studio 里新建该耗材预设后重切。")})
                            continue
                    kept.append(mm)
                comp["mismatches"] = kept
                comp["ok"] = not kept
            # 显式槽位从材料不符自动换预设后，若打印机上报的 ID 与本机预设 ID 无法一一对应，
            # 材料/子类型已匹配就继续切片，但必须明确告知“品牌/型号未严格核对”。
            if auto_fix and switched_unverified_ids:
                checks = comp.get("filament_checks") or []
                already_warned = {int(w.get("filament") or 0) for w in sync_warn_findings
                                  if w.get("id") == "filament_id_unverified"}
                for i, actual_id in switched_unverified_ids.items():
                    ck = checks[i - 1] if 0 < i <= len(checks) else None
                    if (i not in already_warned and ck is not None and ck.get("slot") is not None
                            and ck.get("actual_filament_id") == actual_id
                            and ck.get("expected_filament_id") != actual_id
                            and ck.get("filament_id_match") is None):
                        ck["actual_brand_note"] = "指定槽位自动换预设后，本机预设 ID 与打印机上报 ID 无法严格对应"
                        sync_warn_findings.append({
                            "id": "filament_id_unverified", "source": "sync", "filament": i,
                            "title": f"耗材 {i} 已按指定槽位材料切换，但品牌/型号未严格核对",
                            "detail": (f"{ck.get('slot_label') or '指定槽位'}上报 filament_id={actual_id}，"
                                       f"所选预设《{ck.get('preset')}》的 filament_id={ck.get('expected_filament_id') or '未设置'}；"
                                       f"两者无法确认同一型号。已按材料/子类型匹配的预设继续切片，"
                                       f"如需严格一致，请在 Studio 核对或新建该耗材预设后重切。")})
            ams_map = comp.get("ams_mapping") or {}
            if machine_overrides:
                # 两轮修正合并展示。仅把已匹配的默认方向固定为 Manual 时不报喷嘴不符。
                changes.append(_alignment_change(machine_overrides))
            checks = comp.get("filament_checks") or []
            if (auto_fix and comp.get("ok") and checks and len(checks) == len(fil_names) == len(ams_map)
                    and all(c.get("nozzle_side") in ("left", "right") and c.get("extruder") in (1, 2)
                            and c.get("slot") is not None for c in checks)):
                # 默认方向一致也需写出完整映射，否则 Studio 可能在盘级重新分配，且产物缺少核对依据。
                manual = {"filament_map": [str(c["extruder"]) for c in checks], "filament_map_mode": "Manual"}
                if any(eff_machine_cfg.get(k) != v for k, v in manual.items()):
                    machine_overrides.update(manual)
                    eff_machine_cfg = S._apply_overrides(eff_machine_cfg, manual)
            sync_report = sync.summarize_for_job(snap, comp)
            if machine_overrides:
                sync_report["machine_overrides"] = dict(machine_overrides)
            for w in comp.get("warnings") or []:
                sync_warn_findings.append({
                    "id": w.get("kind") or "sync_warning", "title": w.get("title") or "同步提示",
                    "detail": w.get("detail") or "", "source": "sync"})
            if comp.get("mismatches"):
                lines = "\n".join(f"- {m.get('title')}：{m.get('detail')}" for m in comp["mismatches"])
                raise S.SliceError(
                    "打印机同步核对未通过，没有开始切片：\n" + lines +
                    "\n处理建议：按打印机上实际装的耗材调整 filaments 预设（或先在 AMS / 外挂料盘上装好对应耗材）；"
                    "预设的 filament_id 与槽位不一致时，请换用与槽位同型号的预设（bambu_list_presets 可查），"
                    "或把打印机槽位的耗材改成与预设一致；"
                    "喷嘴流量类型（标准/高流量）或耗材所在喷嘴与切片分配不一致时，把机型预设的 nozzle_volume_type "
                    "改成与打印机一致、filament_map 指向耗材所在喷嘴（1=左、2=右），或让 auto_fix 自动对齐；"
                    "多槽位可用 ams_slot / ams_mapping 指定（AMS 用 0–15，外挂料盘用 254/255）；确实不想核对可传 sync=false。")
        else:
            sync_report = sync.summarize_for_job(snap, {})
            sync_warn_findings.append({
                "id": "sync_skipped", "title": "未能同步打印机状态",
                "detail": (sync_report.get("reason") or "没有取到打印机状态") +
                          "。本次切片没有和打印机上的 AMS / 外挂料盘 / 喷嘴核对，起打前请自行确认。",
                "source": "sync"})
    # 对齐后的机型配置（含喷嘴流量 / filament_map 覆盖）供后续审查与卡片使用
    machine_cfg = eff_machine_cfg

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
                            overrides=eff_overrides or None,
                            machine_overrides=machine_overrides or None, job_prefix="slice", review_pending=True)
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
    plate_ids = (rev.get("stats") or {}).get("plate_ids") or []
    preview_plate = int(plate) or (plate_ids[0] if plate_ids else 0)
    preview_path = review.extract_preview(jdir / job["artifacts"]["gcode_3mf"], preview_plate, jdir)
    preview_source = "studio" if preview_path is not None else ""
    if preview_path is None:
        # 无头 Linux 的 Studio 常因缺 OpenGL 不写 plate_N.png：用输入模型兜底出预览
        fil_stats = (job.get("stats") or {}).get("filaments") or []
        pcolor = next((f.get("color") for f in fil_stats if f.get("color")), None)
        if not pcolor:
            for ck in (sync_report.get("filament_checks") or []):
                if ck.get("actual_color"):
                    pcolor = ck["actual_color"]
                    break
        model_copy = jdir / str((job.get("input") or {}).get("path") or "")
        fb_src = model_copy if model_copy.is_file() else Path(src)
        preview_path, preview_source = previews.fallback_preview(fb_src, jdir, color=pcolor)
        if preview_path is None:
            preview_source = ""
            extra_findings.append({"id": "no_preview", "title": "没有取到预览图",
                                   "detail": "切片 3mf 里没有盘面缩略图（切片器未输出），软件渲染预览也失败了，请人工核对 3mf。",
                                   "source": "review"})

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
        "machine_overrides": machine_overrides,
        "nozzle_audit": (job.get("settings") or {}).get("nozzle_audit"),
        "attempts": attempts,
        "preview": {"file": "preview.png" if preview_path else None, "source": preview_source or None},
    }
    if int(plate) == 0 and preview_source == "studio":
        report["preview"]["plate"] = preview_plate
    job["report"] = report
    job["changes"] = changes
    job["attempts"] = attempts
    if preview_path is not None:
        job["artifacts"]["preview_png"] = "preview.png"
    meta = card.build_card(cfg, job, jdir, process_cfg=process_cfg, machine_cfg=machine_cfg)
    job["artifacts"]["card_html"] = meta["html"]
    report["card"] = meta
    job["status"] = "sliced"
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
