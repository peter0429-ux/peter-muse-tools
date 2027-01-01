"""头less 切片：展开预设 → 调 Bambu Studio 命令行 → 校验产物 → 记 job。"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
import zlib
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


_MODEL_SETTINGS = "Metadata/model_settings.config"
_CONFIG_ERRORS = (LookupError, ValueError, OSError, EOFError, RuntimeError, zipfile.BadZipFile, zlib.error, ET.ParseError)


def _read_settings(zf: zipfile.ZipFile, name: str) -> bytes:
    if zf.namelist().count(name) > 1:
        raise ValueError(f"3MF 中存在多个 {name}，无法确定生效配置")
    return zf.read(name)


def _plate_settings(zf: zipfile.ZipFile) -> ET.Element:
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
    root = ET.fromstring(_read_settings(zf, _MODEL_SETTINGS), parser)
    if root.find("plate") is None:
        raise ValueError(f"{_MODEL_SETTINGS} 中没有 plate 节点")
    return root


def _plate_fields(plate: ET.Element, index: int) -> dict[str, ET.Element]:
    fields = {}
    for node in plate.findall("metadata"):
        key = node.get("key")
        if key in ("filament_map_mode", "filament_maps"):
            if key in fields:
                raise ValueError(f"第 {index} 盘存在重复的 {key}")
            fields[key] = node
    return fields


def _patch_plate_filament_maps(path: Path, filament_map: list[str]) -> None:
    """把项目级耗材→喷嘴映射同步到每个盘，避免盘级 Auto For Flush 覆盖项目设置。"""
    if not filament_map:
        return
    tmp = None
    try:
        with zipfile.ZipFile(path) as src:
            root = _plate_settings(src)
            changed = False
            for index, plate in enumerate(root.findall("plate"), 1):
                fields = _plate_fields(plate, index)
                for key, value in (("filament_map_mode", "Manual"), ("filament_maps", " ".join(filament_map))):
                    node = fields.get(key)
                    if node is None:
                        node = ET.SubElement(plate, "metadata", {"key": key})
                    if node.get("value") != value:
                        node.set("value", value)
                        changed = True
            if not changed:
                return

            # 仅配置需要整体解析。G-code / 模型按块复制，所有文件关闭后再原子替换。
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fh:
                tmp = Path(fh.name)
                with zipfile.ZipFile(fh, "w") as dst:
                    dst.comment = src.comment
                    for info in src.infolist():
                        target = copy.copy(info)  # 写入时 zipfile 会更新 ZipInfo 的偏移、长度与 CRC。
                        if info.filename == _MODEL_SETTINGS:
                            dst.writestr(target, ET.tostring(root, encoding="utf-8", xml_declaration=True))
                        else:
                            with src.open(info) as reader, dst.open(target, "w") as writer:
                                shutil.copyfileobj(reader, writer, length=1 << 20)
        tmp.replace(path)
    except _CONFIG_ERRORS as exc:
        raise SliceError(f"无法同步 3MF 盘级耗材映射（{_MODEL_SETTINGS}）：{exc}") from exc
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _audit_nozzle_config(path: Path, machine_cfg: dict) -> dict:
    """读取最终 3MF，确认喷嘴流量与耗材映射确实写进了产物，而不只是存在于 job.json。"""
    expected_flows = _string_list(machine_cfg.get("nozzle_volume_type") or machine_cfg.get("default_nozzle_volume_type"))
    expected_map = _string_list(machine_cfg.get("filament_map"))
    audit = {"ok": True, "expected_nozzle_volume_type": expected_flows,
             "expected_filament_map": expected_map, "problems": []}
    try:
        with zipfile.ZipFile(path) as zf:
            raw = _read_settings(zf, "Metadata/project_settings.config")
            try:
                project = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                root = ET.fromstring(raw)
                project = {m.attrib.get("key"): m.attrib.get("value") for m in root.findall("metadata")}
            if not isinstance(project, dict):
                raise ValueError("project_settings.config 不是配置对象")
            actual_flows = _string_list(project.get("nozzle_volume_type"))
            actual_map = _string_list(project.get("filament_map"))
            audit["nozzle_volume_type"] = actual_flows
            audit["filament_map"] = actual_map
            audit["filament_map_mode"] = project.get("filament_map_mode")
            if expected_flows and actual_flows != expected_flows:
                audit["problems"].append(f"nozzle_volume_type 导出为 {actual_flows}，预期 {expected_flows}")
            if expected_map and actual_map != expected_map:
                audit["problems"].append(f"filament_map 导出为 {actual_map}，预期 {expected_map}")
            if expected_map:
                if machine_cfg.get("filament_map_mode") == "Manual" and audit["filament_map_mode"] != "Manual":
                    audit["problems"].append(f"项目 filament_map_mode 导出为 {audit['filament_map_mode']}，预期 Manual")
                audit["plates"] = []
                for index, plate in enumerate(_plate_settings(zf).findall("plate"), 1):
                    fields = _plate_fields(plate, index)
                    mode = fields["filament_map_mode"].get("value") if "filament_map_mode" in fields else None
                    values = fields["filament_maps"].get("value", "").split() if "filament_maps" in fields else []
                    audit["plates"].append({"index": index, "filament_map_mode": mode, "filament_maps": values})
                    if mode != "Manual":
                        audit["problems"].append(f"第 {index} 盘 filament_map_mode 导出为 {mode}，预期 Manual")
                    if values != expected_map:
                        audit["problems"].append(f"第 {index} 盘 filament_maps 导出为 {values}，预期 {expected_map}")
    except _CONFIG_ERRORS as exc:
        audit["problems"].append(f"无法读取 3MF 喷嘴配置：{exc}")
    audit["ok"] = not audit["problems"]
    return audit


def plate_entries(zf: zipfile.ZipFile, plate: int) -> dict[int, str]:
    """仅返回指定盘的非空 G-code，0 表示全部盘。忽略同名重复的歧义条目。"""
    entries = {}
    seen = set()
    for info in zf.infolist():
        match = re.fullmatch(r"Metadata/plate_([1-9][0-9]*)\.gcode", info.filename)
        if not match:
            continue
        index = int(match[1])
        if plate != 0 and index != plate:
            continue
        if index in seen:
            entries.pop(index, None)
        elif info.file_size > 0:
            entries[index] = info.filename
        seen.add(index)
    return dict(sorted(entries.items()))


def plate_records(rows: list[dict], indices: list[int], key: str = "id") -> dict[int, dict]:
    """按实际盘号配对统计。仅一个目标盘、一条记录时兼容 Studio 的空编号或 0。"""
    if not isinstance(rows, list):
        return {}
    wanted = set(indices)
    records = {}
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw = str(row[key]).strip() if row.get(key) is not None else ""
        if len(indices) == len(rows) == 1 and raw in ("", "0"):
            return {indices[0]: row}
        if raw.isdecimal() and (index := int(raw)) in wanted:
            if index in seen:
                records.pop(index, None)
            else:
                records[index] = row
            seen.add(index)
    return records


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
        p: dict = {"filaments": [], "index": plate.get("index")}
        for m in plate.findall("metadata"):
            key = m.get("key")
            if key in ("index", "prediction", "weight", "outside"):
                p[key] = m.get("value", "")
        for f in plate.findall("filament"):
            slot = str(f.get("id") or "0").strip()
            if not slot.isdecimal():
                continue
            p["filaments"].append({
                "slot": int(slot),
                "type": f.attrib.get("type", ""),
                "color": f.attrib.get("color", ""),
                "used_g": _to_float(f.attrib.get("used_g")),
                "used_m": _to_float(f.attrib.get("used_m")),
            })
        info["plates"].append(p)
    return info


def slice_info_records(zf: zipfile.ZipFile, indices: list[int]) -> dict[int, dict]:
    """用相同的盘号规则读取 Studio 导出的耗材统计和越界标志。"""
    return plate_records(_parse_slice_info(zf)["plates"], indices, "index")


def _to_float(v) -> float | None:
    try:
        value = float(v)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _plate_filaments(result: dict, info: dict) -> dict[int, dict]:
    """同一盘、同一槽只算一次克数，优先 result.json，XML 补充颜色、材料和米数。"""
    slots = {f["slot"]: dict(f) for f in info.get("filaments", [])}
    grams: dict[int, float] = {}
    for f in result.get("filaments") or []:
        if not isinstance(f, dict):
            continue
        sid = str(f.get("id") or "0").strip()
        used = _to_float(f.get("total_used_g"))
        if sid.isdecimal() and used is not None:
            slot = int(sid)
            grams[slot] = grams.get(slot, 0.0) + used
    # 若 JSON 的耗材编号从 0 开始，仅在两套编号完整对应时转换。
    if 0 in grams and {s + 1 for s in grams} == set(slots):
        grams = {s + 1: value for s, value in grams.items()}
    for slot, value in grams.items():
        slots.setdefault(slot, {"slot": slot})["used_g"] = value
    return slots


def _collect_stats(job_dir: Path, gcode_3mf: Path, plate: int, *, result: dict | None = None) -> dict:
    """按有 G-code 的目标盘合并统计，避免把别的盘或首盘的耗材当成全部。"""
    stats: dict = {"predicted_time_s": None, "weight_g": None, "filaments": [], "plates": []}
    if result is None:
        try:
            result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = {}
    try:
        with zipfile.ZipFile(gcode_3mf) as zf:
            indices = list(plate_entries(zf, plate))
            details = slice_info_records(zf, indices)
    except (zipfile.BadZipFile, OSError):
        return stats

    results = plate_records(result.get("sliced_plates") or [], indices) if isinstance(result, dict) else {}
    used: dict[int, dict] = {}
    times, weights = [], []
    for index in indices:
        entry, detail = results.get(index, {}), details.get(index, {})
        seconds = _to_float(entry.get("total_predication"))
        if seconds is None:
            seconds = _to_float(detail.get("prediction"))
        slots = _plate_filaments(entry, detail)
        weight = _to_float(detail.get("weight"))
        if (entry.get("filaments") or weight is None) and slots and all(f.get("used_g") is not None for f in slots.values()):
            weight = sum(f["used_g"] for f in slots.values())
        if seconds is not None:
            times.append(seconds)
        if weight is not None:
            weights.append(weight)
        stats["plates"].append({"index": index,
                                "predicted_time_s": round(seconds) if seconds is not None else None,
                                "weight_g": round(weight, 2) if weight is not None else None})
        for slot, filament in slots.items():
            item = used.setdefault(slot, {"slot": slot})
            for key in ("type", "color"):
                if filament.get(key):
                    item.setdefault(key, filament[key])
            for key in ("used_g", "used_m"):
                if filament.get(key) is not None:
                    item[key] = item.get(key, 0.0) + filament[key]

    # 部分盘缺数据时保留分盘明细，不把已知部分误报为总量。
    if times and len(times) == len(indices):
        stats["predicted_time_s"] = round(sum(times))
    if weights and len(weights) == len(indices):
        stats["weight_g"] = round(sum(weights), 2)
    for slot in sorted(used):
        item = used[slot]
        for key in ("used_g", "used_m"):
            if key in item:
                item[key] = round(item[key], 2)
        stats["filaments"].append(item)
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
    review_pending: bool = False,
) -> dict:
    """把 model_path 的指定盘或全部盘切成 .gcode.3mf，返回并落盘 job 记录。

    overrides 覆盖工艺预设；machine_overrides 覆盖机型预设（如按打印机实际喷嘴设置的
    nozzle_volume_type / default_nozzle_volume_type，以及耗材→挤出机的 filament_map）。
    review_pending=True 时先记为 reviewing，等上层完成审查后再决定能否预检和起打。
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
            if not isinstance(result, dict):
                result = {}
        except (OSError, ValueError):
            result = {}
    err_string = str(result.get("error_string") or "")
    result_rc = result.get("return_code", 0 if result else None)
    failed = (rc != 0) or (result_rc not in (0, None)) or (err_string not in ("", "Success.", "Success"))

    out_3mf = jdir / "out.3mf"
    entries = {}
    if out_3mf.is_file():
        try:
            with zipfile.ZipFile(out_3mf) as zf:
                entries = plate_entries(zf, int(plate))
        except (OSError, zipfile.BadZipFile):
            pass
    if not failed and not entries:
        failed = True
        expected = f"Metadata/plate_{int(plate)}.gcode" if int(plate) else "Metadata/plate_N.gcode"
        err_string = f"切片产物缺少可用的 {expected}（需名称唯一且内容非空）"
    nozzle_audit = None
    if not failed:
        # 通过产物审计之后才发布为 .gcode.3mf；失败时保留 out.3mf 和失败任务用于排查。
        explicit_map = _string_list(machine_cfg.get("filament_map"))
        try:
            if explicit_map:
                _patch_plate_filament_maps(out_3mf, explicit_map)
            nozzle_audit = _audit_nozzle_config(out_3mf, machine_cfg)
        except SliceError as exc:
            nozzle_audit = {"ok": False, "expected_filament_map": explicit_map, "problems": [str(exc)]}
        if not nozzle_audit["ok"]:
            failed = True
            err_string = "切片产物喷嘴配置核对失败：" + "；".join(nozzle_audit["problems"])

    if not failed:
        final_name = f"{jobs_mod.safe_stem(src.name)}.gcode.3mf"
        final_path = jdir / final_name
        out_3mf.replace(final_path)
        # 去掉 3MF 之外残留的 plate_*.gcode 临时文件。
        for g in jdir.glob("plate_*.gcode"):
            try:
                g.unlink()
            except OSError:
                pass
        stats = _collect_stats(jdir, final_path, int(plate), result=result)
        job = {
            "job_id": job_id,
            "kind": "slice",
            "status": "reviewing" if review_pending else "sliced",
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
                "plate_gcode_entries": list(entries.values()),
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
    if nozzle_audit is not None:
        job["settings"]["nozzle_audit"] = nozzle_audit
        job["settings"]["machine_overrides"] = machine_overrides or {}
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
