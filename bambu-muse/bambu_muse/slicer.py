"""头less 切片：展开预设 → 调 Bambu Studio 命令行 → 校验产物 → 记 job。"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import time
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from . import __version__
from . import jobs as jobs_mod
from .presets import PresetError, PresetLibrary, find_user_preset_dirs, pick
from .studio import Studio, locate, run_prefix


class SliceError(RuntimeError):
    pass


def user_dirs_from_cfg(cfg: dict) -> list[Path]:
    """Studio 用户自建预设目录（config studio.user_dir 或自动探测）。"""
    extra = str((cfg.get("studio") or {}).get("user_dir") or "").strip()
    return find_user_preset_dirs(extra)


def load_env(cfg: dict) -> tuple[Studio, PresetLibrary]:
    studio = locate(cfg)
    if studio.profiles_dir is None:
        raise SliceError(
            "找到 Bambu Studio 可执行文件，但没找到它的 BBL 预设目录（resources/profiles/BBL）。"
            f"二进制：{studio.binary}。请在 config.json 的 studio.resources 里填 Studio 的 resources 目录。")
    return studio, PresetLibrary(studio.profiles_dir, user_dirs=user_dirs_from_cfg(cfg))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_name(lib: PresetLibrary, kind: str, wanted: str) -> str:
    names = lib.list(kind)
    hit = pick(names, wanted)
    if hit:
        return hit
    sug = lib.suggest(kind, wanted)
    tail = "；可选：" + "、".join(sug[:6]) if sug else ""
    raise PresetError(f"{kind} 预设不存在：{wanted}{tail}")


def _coerce(v):
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return str(v)
    return v


def _apply_overrides(config: dict, overrides: dict | None) -> dict:
    out = dict(config)
    for k, v in (overrides or {}).items():
        out[str(k)] = _coerce(v)
    return out


def _string_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [v.strip() for v in str(value).split(";") if v.strip()]


def _patch_plate_filament_maps(path: Path, filament_map: list[str]) -> None:
    """把项目级耗材→喷嘴映射同步到每个盘，避免盘级 Auto For Flush 覆盖项目设置。"""
    tmp = path.with_name(path.name + ".tmp")
    with zipfile.ZipFile(path, "r") as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "Metadata/model_settings.config":
                try:
                    root = ET.fromstring(data)
                    for plate in root.findall("plate"):
                        for key, value in (("filament_map_mode", "Manual"),
                                           ("filament_maps", " ".join(filament_map))):
                            node = plate.find(f"metadata[@key='{key}']")
                            if node is None:
                                node = ET.SubElement(plate, "metadata", {"key": key})
                            node.set("value", value)
                    data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                except (ET.ParseError, TypeError):
                    pass
            dst.writestr(info, data)
    tmp.replace(path)


def _audit_nozzle_config(path: Path, machine_cfg: dict) -> dict:
    """读取最终 3MF，确认喷嘴流量与耗材映射确实写进了产物，而不只是存在于 job.json。"""
    expected_flows = _string_list(machine_cfg.get("nozzle_volume_type") or machine_cfg.get("default_nozzle_volume_type"))
    expected_map = _string_list(machine_cfg.get("filament_map"))
    audit = {"ok": True, "expected_nozzle_volume_type": expected_flows,
             "expected_filament_map": expected_map, "problems": []}
    try:
        with zipfile.ZipFile(path) as zf:
            raw = zf.read("Metadata/project_settings.config")
            try:
                project = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                root = ET.fromstring(raw)
                project = {m.attrib.get("key"): m.attrib.get("value") for m in root.findall("metadata")}
            actual_flows = _string_list(project.get("nozzle_volume_type"))
            actual_map = _string_list(project.get("filament_map"))
            audit["nozzle_volume_type"] = actual_flows
            audit["filament_map"] = actual_map
            audit["filament_map_mode"] = project.get("filament_map_mode")
            if expected_flows and actual_flows != expected_flows:
                audit["problems"].append(f"nozzle_volume_type 导出为 {actual_flows}，预期 {expected_flows}")
            if expected_map and actual_map != expected_map:
                audit["problems"].append(f"filament_map 导出为 {actual_map}，预期 {expected_map}")
    except (KeyError, OSError, zipfile.BadZipFile, ET.ParseError) as exc:
        audit["problems"].append(f"无法读取 3MF 喷嘴配置：{exc}")
    audit["ok"] = not audit["problems"]
    return audit


def _parse_slice_info(zf: zipfile.ZipFile) -> dict:
    info: dict = {"plates": []}
    try:
        raw = zf.read("Metadata/slice_info.config")
    except KeyError:
        return info
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return info
    for plate in root.findall("plate"):
        p: dict = {"filaments": []}
        for m in plate.findall("metadata"):
            p[m.attrib.get("key", "")] = m.attrib.get("value", "")
        for f in plate.findall("filament"):
            p["filaments"].append({
                "slot": int(f.attrib.get("id", "0") or 0),
                "type": f.attrib.get("type", ""),
                "color": f.attrib.get("color", ""),
                "used_g": _to_float(f.attrib.get("used_g")),
                "used_m": _to_float(f.attrib.get("used_m")),
            })
        info["plates"].append(p)
    return info


def _to_float(v) -> float | None:
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _collect_stats(job_dir: Path, gcode_3mf: Path, plate: int) -> dict:
    """优先读 result.json（更精确），回退到 3mf 里的 slice_info.config。"""
    stats: dict = {"predicted_time_s": None, "weight_g": None, "filaments": [], "plates": []}

    result_p = job_dir / "result.json"
    result = None
    if result_p.is_file():
        try:
            result = json.loads(result_p.read_text(encoding="utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            result = None

    if result:
        plates = result.get("sliced_plates") or []
        chosen = plates
        if plate >= 1:
            chosen = [p for p in plates if int(p.get("id", 0) or 0) == plate] or plates
        times = [float(p.get("total_predication") or 0) for p in chosen if p.get("total_predication")]
        if times:
            stats["predicted_time_s"] = round(sum(times))
        used: dict[int, dict] = {}
        for p in chosen:
            for f in p.get("filaments") or []:
                sid = int(f.get("id") or 0)
                cur = used.setdefault(sid, {"slot": sid, "used_g": 0.0})
                cur["used_g"] = round(cur["used_g"] + float(f.get("total_used_g") or 0), 2)
        if used:
            stats["filaments"] = [used[k] for k in sorted(used)]
            stats["weight_g"] = round(sum(v["used_g"] for v in used.values()), 2)

    # slice_info.config 补充材料/颜色/重量，并兜底
    try:
        with zipfile.ZipFile(gcode_3mf) as zf:
            info = _parse_slice_info(zf)
    except (zipfile.BadZipFile, OSError):
        info = {"plates": []}

    for p in info.get("plates"):
        stats["plates"].append({
            "index": int(p.get("index") or 0),
            "predicted_time_s": int(float(p.get("prediction") or 0) or 0),
            "weight_g": _to_float(p.get("weight")),
        })
    if info.get("plates"):
        chosen = info["plates"]
        if plate >= 1:
            chosen = [p for p in chosen if int(p.get("index") or 0) == plate] or chosen
        if stats["predicted_time_s"] is None:
            pred = sum(float(p.get("prediction") or 0) for p in chosen)
            stats["predicted_time_s"] = round(pred) if pred else None
        if stats["weight_g"] is None:
            w = sum(float(p.get("weight") or 0) for p in chosen)
            stats["weight_g"] = round(w, 2) if w else None
        by_slot = {f["slot"]: f for f in stats["filaments"]}
        merged: list[dict] = []
        for f in chosen[0].get("filaments", []):
            slot = f["slot"]
            item = dict(by_slot.get(slot, {"slot": slot}))
            item.update({k: v for k, v in f.items() if v not in (None, "")})
            merged.append(item)
        if merged:
            stats["filaments"] = merged
    return stats


def _fmt_duration(sec: int | None) -> str:
    if not sec:
        return "未知"
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h} 小时 {m} 分"
    if m:
        return f"{m} 分 {s} 秒"
    return f"{s} 秒"


def slice_model(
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
    machine_overrides: dict | None = None,
    job_prefix: str = "slice",
) -> dict:
    """把 model_path 切成一盘 .gcode.3mf，返回并落盘 job 记录。

    overrides 覆盖工艺预设；machine_overrides 覆盖机型预设（如按打印机实际喷嘴设置的
    nozzle_volume_type / default_nozzle_volume_type，以及耗材→挤出机的 filament_map）。
    """
    printer_key = printer or cfg.get("default_printer") or "x2d"
    printers = cfg.get("printers") or {}
    if printer_key not in printers:
        raise SliceError(f"未知打印机：{printer_key}（配置里有：{', '.join(printers)}）")
    pconf = printers[printer_key]
    src = Path(model_path).expanduser()
    if not src.is_file():
        raise SliceError(f"模型文件不存在：{src}")
    ext = src.suffix.lower()
    if ext not in (".stl", ".3mf", ".step", ".stp", ".obj"):
        raise SliceError(f"不支持的模型格式：{ext}（支持 .stl / .3mf / .step / .stp / .obj）")
    if int(plate) < 0:
        raise SliceError("plate 必须 >= 0（0=全部盘，1=第一盘）")

    studio, lib = load_env(cfg)
    machine_name = _resolve_name(lib, "machine", pconf["machine_preset"])
    process_name = _resolve_name(lib, "process", process or pconf["process_preset"])
    fil_names = filaments or [pconf["filament_preset"]]
    fil_names = [_resolve_name(lib, "filament", f) for f in fil_names]

    machine_cfg = _apply_overrides(lib.resolve("machine", machine_name), machine_overrides)
    process_cfg = _apply_overrides(lib.resolve("process", process_name), overrides)
    fil_cfgs = [lib.resolve("filament", f) for f in fil_names]

    job_id = jobs_mod.new_id(job_prefix)
    jdir = jobs_mod.job_dir(cfg, job_id)
    (jdir / "input").mkdir(exist_ok=True)
    (jdir / "settings").mkdir(exist_ok=True)

    safe_name = jobs_mod.safe_stem(src.name) + ext
    model_copy = jdir / "input" / safe_name
    shutil.copy2(src, model_copy)

    def dump(obj, name: str) -> str:
        p = jdir / "settings" / name
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return str(p)

    m_path = dump(machine_cfg, "machine.json")
    p_path = dump(process_cfg, "process.json")
    f_paths = [dump(c, f"filament_{i + 1}.json") for i, c in enumerate(fil_cfgs)]

    # 注意：不要给 --datadir 指向空目录，实测 Studio 会直接以 -2 退出
    args = [*studio.cmd,
            "--debug", "2",
            "--load-settings", f"{m_path};{p_path}",
            "--load-filaments", ";".join(f_paths)]
    if orient:
        # 实测（Studio 02.07.x）：裸 --orient 会直接以 -2 退出，必须带值
        args += ["--orient", "1"]
    args += ["--arrange", "1" if arrange else "0",
             "--slice", str(int(plate)),
             "--export-3mf", "out.3mf",
             "--outputdir", str(jdir),
             str(model_copy)]

    full = run_prefix(cfg, studio) + args
    (jdir / "command.txt").write_text(" ".join(full) + "\n", encoding="utf-8")
    timeout = int((cfg.get("studio") or {}).get("timeout_s") or 420)
    t0 = time.time()
    try:
        proc = subprocess.run(full, cwd=str(jdir), capture_output=True, timeout=timeout)
        rc, out, err = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        rc = -9
        out = exc.stdout or b""
        err = (exc.stderr or b"") + f"\n[timeout after {timeout}s]".encode()
    elapsed = round(time.time() - t0, 1)
    (jdir / "slice.log").write_bytes((out or b"") + b"\n--- stderr ---\n" + (err or b""))

    # 结果判定：看 result.json 的 return_code / error_string，再看产物
    result_p = jdir / "result.json"
    result: dict = {}
    if result_p.is_file():
        try:
            result = json.loads(result_p.read_text(encoding="utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            result = {}
    err_string = str(result.get("error_string") or "")
    result_rc = result.get("return_code", 0 if result else None)
    failed = (rc != 0) or (result_rc not in (0, None)) or (err_string not in ("", "Success.", "Success"))

    out_3mf = jdir / "out.3mf"
    gcode_entry = None
    if out_3mf.is_file():
        try:
            with zipfile.ZipFile(out_3mf) as zf:
                names = zf.namelist()
                gcodes = sorted(n for n in names if n.startswith("Metadata/plate_") and n.endswith(".gcode"))
                if int(plate) >= 1:
                    gcode_entry = f"Metadata/plate_{int(plate)}.gcode" if f"Metadata/plate_{int(plate)}.gcode" in gcodes else (gcodes[0] if gcodes else None)
                else:
                    gcode_entry = gcodes[0] if gcodes else None
        except zipfile.BadZipFile:
            gcode_entry = None
    if not failed and gcode_entry:
        # 去掉 out.3mf 里 gcode zip 之外残留的 plate_*.gcode 临时文件
        final_name = f"{jobs_mod.safe_stem(src.name)}.gcode.3mf"
        final_path = jdir / final_name
        if final_path.exists():
            final_path.unlink()
        out_3mf.replace(final_path)
        explicit_map = _string_list(machine_cfg.get("filament_map"))
        if explicit_map:
            _patch_plate_filament_maps(final_path, explicit_map)
        nozzle_audit = _audit_nozzle_config(final_path, machine_cfg)
        if not nozzle_audit["ok"]:
            raise SliceError("切片产物喷嘴配置核对失败：" + "；".join(nozzle_audit["problems"]))
        for g in jdir.glob("plate_*.gcode"):
            try:
                g.unlink()
            except OSError:
                pass
        stats = _collect_stats(jdir, final_path, int(plate))
        job = {
            "job_id": job_id,
            "kind": "slice",
            "status": "sliced",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "app_version": __version__,
            "printer": printer_key,
            "printer_model": pconf.get("model"),
            "input": {"name": src.name, "path": f"input/{safe_name}",
                      "bytes": model_copy.stat().st_size, "sha256": _sha256(model_copy)},
            "settings": {
                "machine_preset": machine_name,
                "process_preset": process_name,
                "filament_presets": fil_names,
                "plate": int(plate),
                "arrange": bool(arrange),
                "orient": bool(orient),
                "overrides": {str(k): _coerce(v) for k, v in (overrides or {}).items()},
                "machine_overrides": {str(k): v for k, v in (machine_overrides or {}).items()},
                "nozzle_audit": nozzle_audit,
            },
            "artifacts": {
                "gcode_3mf": final_name,
                "gcode_3mf_bytes": final_path.stat().st_size,
                "gcode_3mf_sha256": _sha256(final_path),
                "plate_gcode_entries": gcode_entry and [gcode_entry],
            },
            "stats": stats,
            "slicer": {"return_code": rc, "result_code": result_rc, "error_string": err_string,
                       "elapsed_s": elapsed, "studio": " ".join(studio.cmd)},
        }
        jobs_mod.save(cfg, job)
        return job

    # 失败：留下现场（job.json 标 failed）再抛错
    log_tail = ((err or b"")[-1200:] + b"\n" + (out or b"")[-1200:]).decode("utf-8", "replace").strip()
    reason = err_string or (f"exit code {rc}" if rc else "切片失败（未产出 G-code）")
    if "xcb" in log_tail.lower() or "could not connect to display" in log_tail.lower() or "qt.qpa" in log_tail.lower():
        reason += "；疑似缺少图形环境：请安装 xvfb（sudo apt install -y xvfb）或确认未禁用 use_xvfb"
    if "not compatible with the plate type" in (err_string + " " + log_tail).lower():
        reason += (f"；耗材与 Studio 默认热床板类型不兼容：在 config.json 的 printers.{printer_key}.plate_type "
                   f"填你实际用的打印板（如 Textured PEI Plate / High Temp Plate / Cool Plate SuperTack），"
                   f"或在 overrides 里传 curr_bed_type 后重试")
    job = {
        "job_id": job_id, "kind": "slice", "status": "failed",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "printer": printer_key,
        "input": {"name": src.name, "path": f"input/{safe_name}"},
        "settings": {"machine_preset": machine_name, "process_preset": process_name,
                     "filament_presets": fil_names, "plate": int(plate), "overrides": overrides or {}},
        "error": reason.strip(),
        "slicer": {"return_code": rc, "result_code": result_rc, "error_string": err_string,
                   "elapsed_s": elapsed, "log_tail": log_tail[-800:]},
    }
    jobs_mod.save(cfg, job)
    raise SliceError(f"切片失败（job {job_id}）：{reason.strip()}" + (f" | 日志尾部：{log_tail[-400:]}" if log_tail else ""))


def slice_summary(job: dict) -> dict:
    """给 MCP / CLI 的精简视图。"""
    s = job.get("settings") or {}
    st = job.get("stats") or {}
    art = job.get("artifacts") or {}
    rep = job.get("report") or {}
    rv = rep.get("review") or {}
    return {
        "job_id": job.get("job_id"),
        "status": job.get("status"),
        "printer": job.get("printer"),
        "model": (job.get("input") or {}).get("name"),
        "process": s.get("process_preset"),
        "filaments": s.get("filament_presets"),
        "plate": s.get("plate"),
        "gcode_3mf": art.get("gcode_3mf"),
        "predicted_time_s": st.get("predicted_time_s"),
        "predicted_time_text": _fmt_duration(st.get("predicted_time_s")),
        "weight_g": st.get("weight_g"),
        "filament_stats": st.get("filaments"),
        "error": job.get("error"),
        # 0.2.0：检查卡 / 修正 / 警告 / AMS 槽位映射
        "card_status": rep.get("status"),
        "card_headline": rep.get("headline"),
        "preview_png": art.get("preview_png"),
        "card_html": art.get("card_html"),
        "changes": [c.get("title") for c in (rep.get("changes") or job.get("changes") or [])],
        "warnings": [w.get("title") for w in (rv.get("warnings") or [])],
        "errors": [e.get("title") for e in (rv.get("errors") or [])],
        "ams_mapping": rep.get("ams_mapping") or None,
    }


format_duration = _fmt_duration
