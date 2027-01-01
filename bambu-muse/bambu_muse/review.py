"""切片结果审查：抽预览图 + 检查可验证的问题（越界、空盘、悬垂无支撑、切片器警告…）。

只做「能真实验证」的检查：每条结论都能在结果文件 / G-code / 模型网格里找到依据，
不猜、不糊弄。能自动修正的（如越界 → 开启排盘重切）标出 auto_fix，由 workflow 执行并记录。
"""
from __future__ import annotations

import json
import math
import re
import struct
import zipfile
import zlib
from pathlib import Path

from .slicer import plate_entries, plate_records, slice_info_records

OVERHANG_MIN_MM2 = 40.0      # 朝下悬垂面累计超过这个面积才提示（太小的是细节，不算问题）
BED_TOLERANCE_MM = 0.75
LONG_PRINT_S = 12 * 3600


# --------------------------------------------------------------------------- #
# 预览图
# --------------------------------------------------------------------------- #

def extract_preview(gcode_3mf: str | Path, plate: int, out_dir: str | Path) -> Path | None:
    """从切片 3mf 里取出 Bambu Studio 生成的盘面预览缩略图，存为 <out_dir>/preview.png。"""
    src = Path(gcode_3mf)
    out = Path(out_dir) / "preview.png"
    try:
        with zipfile.ZipFile(src) as zf:
            entries = plate_entries(zf, plate)
            if not entries:
                return None
            index = min(entries)
            names = set(zf.namelist())
            for prefix in ("plate", "plate_no_light", "top"):
                name = f"Metadata/{prefix}_{index}.png"
                if name in names:
                    data = zf.read(name)
                    if data.startswith(b"\x89PNG\r\n\x1a\n"):
                        out.write_bytes(data)
                        return out
            return None
    except (OSError, zipfile.BadZipFile, KeyError):
        return None


# --------------------------------------------------------------------------- #
# 可打印区域
# --------------------------------------------------------------------------- #

def printable_limits(machine_cfg: dict | None) -> dict | None:
    """从机型预设的 printable_area / printable_height 解析出可打印范围（mm）。"""
    if not machine_cfg:
        return None
    raw = machine_cfg.get("printable_area")
    if isinstance(raw, str):
        raw = re.split(r"[,\s]+", raw.strip())
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    pts: list[tuple[float, float]] = []
    for item in raw:
        m = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*[xX,]\s*(-?\d+(?:\.\d+)?)\s*$", str(item))
        if m:
            pts.append((float(m.group(1)), float(m.group(2))))
    if len(pts) < 2:
        return None
    try:
        z_max = float(machine_cfg.get("printable_height") or 256)
    except (TypeError, ValueError):
        z_max = 256.0
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return {"x_min": min(xs), "x_max": max(xs), "y_min": min(ys), "y_max": max(ys), "z_max": z_max}


def _truthy(v) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# --------------------------------------------------------------------------- #
# STL 悬垂面统计（纯标准库）
# --------------------------------------------------------------------------- #

def _stl_triangles(path: Path, *, stream: bool = False):
    """悬垂审查按块迭代，软件预览需要多次遍历，默认仍返回列表。"""
    def read():
        with path.open("rb") as src:
            header = src.read(84)
            count = struct.unpack_from("<I", header, 80)[0] if len(header) == 84 else 0
            face = struct.Struct("<12x9f2x")  # 跳过法向量和属性，只解包三个顶点
            if count and 84 + count * face.size <= src.seek(0, 2):
                src.seek(84)
                while count:
                    size = min(count, 1024)
                    data = src.read(size * face.size)
                    if len(data) != size * face.size:
                        raise ValueError("二进制 STL 三角面数据不完整")
                    for v in face.iter_unpack(data):
                        yield v[:3], v[3:6], v[6:]
                    count -= size
                return

        number = r"(-?\d*\.?\d+(?:[eE][-+]?\d+)?)"
        vertex = re.compile(rf"vertex\s+{number}\s+{number}\s+{number}")
        cur = []
        chunk = 64 * 1024
        tail = ""
        with path.open("r", encoding="utf-8", errors="replace") as src:
            while True:
                block = src.read(chunk)
                text = tail + block
                if len(block) == chunk:
                    # 把最后一个顶点留给下一块，包括跨块的 vertex 关键字和科学计数法。
                    split = text.rfind("vertex", -chunk - 5)
                    if split < 0:
                        split = len(text) - 5
                    text, tail = text[:split], text[split:]
                for match in vertex.finditer(text):
                    cur.append((float(match[1]), float(match[2]), float(match[3])))
                    if len(cur) == 3:
                        yield cur[0], cur[1], cur[2]
                        cur.clear()
                if len(block) < chunk:
                    return

    return read() if stream else list(read())


def overhang_stats(path: str | Path, *, bed_tol: float = 0.5, max_angle_cos: float = 0.7071) -> dict:
    """统计朝下悬垂面（与竖直方向夹角 > 45°、且不贴在热床上）的总面积 mm²。"""
    p = Path(path)
    if not p.is_file() or p.suffix.lower() != ".stl":
        return {"ok": False, "reason": "只对 STL 做悬垂面统计"}
    area = 0.0
    faces = triangles = 0
    zmin, zmax = math.inf, -math.inf
    try:
        for a, b, c in _stl_triangles(p, stream=True):
            triangles += 1
            zmin = min(zmin, a[2], b[2], c[2])
            zmax = max(zmax, a[2], b[2], c[2])
            if min(a[2], b[2], c[2]) <= bed_tol:
                continue  # 贴床的底面 / 贴床的底边倒角不算
            ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
            vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
            nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
            mag = math.sqrt(nx * nx + ny * ny + nz * nz)
            if mag <= 1e-12 or nz / mag > -max_angle_cos:
                continue
            area += 0.5 * mag
            faces += 1
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"STL 解析失败：{exc}"}
    return {"ok": True, "area_mm2": round(area, 1), "faces": faces, "triangles": triangles,
            "z_min": round(zmin, 2) if triangles else None, "z_max": round(zmax, 2) if triangles else None}


# --------------------------------------------------------------------------- #
# 综合检查
# --------------------------------------------------------------------------- #

def _finding(fid: str, title: str, detail: str, **extra) -> dict:
    return {"id": fid, "title": title, "detail": detail, **extra}


def _studio_geometry(zf: zipfile.ZipFile, index: int, gcode: str) -> tuple[list[dict], float] | None:
    """Studio 2.7 的 XY 角点和整盘最高 Z 分别在同盘 JSON 与 G-code 头中。"""
    name = f"Metadata/plate_{index}.json"
    try:
        if zf.namelist().count(name) != 1 or zf.getinfo(name).file_size > 4 * 1024**2:
            return None
        data = json.loads(zf.read(name))
        boxes = data.get("bbox_objects") if isinstance(data, dict) else None
        if not isinstance(boxes, list) or not boxes:
            return None
        objects = []
        for obj in boxes:
            box = obj.get("bbox") if isinstance(obj, dict) else None
            if not isinstance(box, list) or len(box) != 4 or not all(
                    type(v) in (float, int) and math.isfinite(v) for v in box):
                return None
            x, y, xmax, ymax = box
            if xmax <= x or ymax <= y:
                return None
            objects.append({"name": obj.get("name"), "bbox": {
                "x": x, "y": y, "width": xmax - x, "depth": ymax - y}})

        # layer_height 是层高。max_z_height 是整盘数据，不能归给某个模型。
        with zf.open(gcode) as stream:
            lines = stream.read(64 * 1024).splitlines()
        if not lines or lines[0].strip() != b"; HEADER_BLOCK_START":
            return None
        header = lines[1:lines.index(b"; HEADER_BLOCK_END")]
        heights = [line.split(b":", 1)[1] for line in header if line.startswith(b"; max_z_height:")]
        if len(heights) != 1:
            return None
        height = float(heights[0])
        if math.isfinite(height) and height > 0:
            return objects, height
    except (KeyError, ValueError, OSError, RuntimeError, OverflowError, EOFError, zipfile.BadZipFile, zlib.error):
        pass
    return None


def _plate_bounds(objects: list[dict], limits: dict) -> tuple[list[str], list[str]]:
    outside: list[str] = []
    too_tall: list[str] = []
    for o in objects:
        bb = o.get("bbox") or {}
        if not isinstance(bb, dict):
            continue
        try:
            x = float(bb.get("x", 0)); y = float(bb.get("y", 0))
            w = float(bb.get("width", 0)); d = float(bb.get("depth", 0)); h = float(bb.get("height", 0))
        except (TypeError, ValueError):
            continue
        name = str(o.get("name") or "?")
        if (x < limits["x_min"] - BED_TOLERANCE_MM or x + w > limits["x_max"] + BED_TOLERANCE_MM
                or y < limits["y_min"] - BED_TOLERANCE_MM or y + d > limits["y_max"] + BED_TOLERANCE_MM):
            outside.append(f"{name} 占 X {x:.1f}~{x + w:.1f}、Y {y:.1f}~{y + d:.1f} mm"
                           f"（可打印区 X {limits['x_min']:g}~{limits['x_max']:g}、Y {limits['y_min']:g}~{limits['y_max']:g}）")
        if h > limits["z_max"] + 0.01:
            too_tall.append(f"{name} 高 {h:.1f} mm（机型最大 {limits['z_max']:g} mm）")
    return outside, too_tall


def inspect(job: dict, job_dir: str | Path, *, machine_cfg: dict | None = None,
            process_cfg: dict | None = None, model_path: str | Path | None = None) -> dict:
    """审查一次切片：返回 {ok, errors, warnings, checks, stats}。"""
    jdir = Path(job_dir)
    settings = job.get("settings") or {}
    plate = int(settings["plate"]) if settings.get("plate") is not None else 1
    errors: list[dict] = []
    warnings: list[dict] = []
    checks: list[dict] = []
    stats: dict = {}

    def check(cid: str, label: str, ok: bool, detail: str, skipped: bool = False, *, index: int | None = None) -> None:
        item = {"id": cid, "label": label, "ok": bool(ok), "detail": detail, "skipped": skipped}
        if index is not None:
            item["plate"] = index
            if plate == 0:
                item["label"] = f"第 {index} 盘 · {label}"
        checks.append(item)

    # 1) 正盘号只审查指定盘，0 则审查产物中所有有效的 G-code 盘。
    art = job.get("artifacts") or {}
    g3mf = jdir / str(art.get("gcode_3mf") or "")
    try:
        result = json.loads((jdir / "result.json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, RecursionError):
        result = {}
    rows = result.get("sliced_plates") if isinstance(result, dict) else None
    geometry = {}
    try:
        with zipfile.ZipFile(g3mf) as zf:
            entries = plate_entries(zf, plate)
            indices = list(entries)
            records = plate_records(rows, indices) if isinstance(rows, list) else {}
            details = slice_info_records(zf, indices)
            for index, record in records.items():
                triangles = record.get("triangle_count")
                if "objects" not in record and type(triangles) is int and triangles > 0:
                    geometry[index] = _studio_geometry(zf, index, entries[index])
    except (OSError, zipfile.BadZipFile):
        indices = []
    stats["plate_ids"] = indices
    if not indices:
        target = f"第 {plate} 盘" if plate else "任何盘"
        errors.append(_finding("missing_gcode", "没有生成可打印的 G-code", f"切片产物中未找到{target}的有效 G-code，无法起打。"))
        check("gcode", "G-code 产物", False, "缺失")
        return {"ok": False, "errors": errors, "warnings": warnings, "checks": checks, "stats": stats}
    check("gcode", "G-code 产物", True, "已生成盘 G-code，盘号 " + "、".join(map(str, indices)))

    # 2) 只接受与产物对应的盘信息。无法核实盘信息和确实空盘分开报告。
    limits = printable_limits(machine_cfg)
    stats["objects"] = 0
    for index in indices:
        prefix = f"第 {index} 盘 · " if plate == 0 else ""
        entry = records.get(index, {})
        objects = entry.get("objects")
        plate_height = None
        if (measured := geometry.get(index)) is not None:
            objects, plate_height = measured
        if not isinstance(objects, list) or not all(isinstance(o, dict) for o in objects):
            errors.append(_finding("missing_plate_info", "无法核对盘面内容",
                                   f"无法从 result.json 和切片产物核实第 {index} 盘的模型信息，请检查切片结果。", plate=index))
            check("plate", "盘面内容", False, "缺少对应盘信息", index=index)
            continue

        # 3) 空盘
        stats["objects"] += len(objects)
        if not objects:
            errors.append(_finding("empty_plate", prefix + "这一盘没有模型",
                                   "切片结果里找不到任何模型，检查模型/盘号是否正确。", plate=index))
            check("plate", "盘面内容", False, "无模型", index=index)
        else:
            names = "、".join(str(o.get("name") or "?") for o in objects[:4])
            check("plate", "盘面内容", True, f"{len(objects)} 个模型（{names}）", index=index)

        # 4) 越界、超高可以在同一盘同时出现。
        flagged = _truthy(details.get(index, {}).get("outside"))
        if objects and (limits or flagged):
            outside, too_tall = _plate_bounds(objects, limits) if limits else ([], [])
            if flagged and not outside:
                outside.append("Bambu Studio 在 slice_info.config 中将该盘标为越界。")
            if limits and plate_height is not None and plate_height > limits["z_max"] + 0.01:
                too_tall.append(f"本盘最高 {plate_height:.1f} mm（机型最大 {limits['z_max']:g} mm）")
            if outside:
                errors.append(_finding("outside_bed", prefix + "模型超出可打印区域",
                                       "；".join(outside[:3]) + ("…" if len(outside) > 3 else ""),
                                       auto_fix="arrange", plate=index))
            if too_tall:
                errors.append(_finding("too_tall", prefix + "模型高度超过机型上限", "；".join(too_tall[:3]), plate=index))
            if outside or too_tall:
                detail = "越界且超高" if outside and too_tall else ("有模型越界" if outside else "超高")
                check("bounds", "可打印范围", False, detail, index=index)
            else:
                check("bounds", "可打印范围", True, f"全部在 X {limits['x_min']:g}~{limits['x_max']:g} × "
                                                    f"Y {limits['y_min']:g}~{limits['y_max']:g} × Z {limits['z_max']:g} mm 内",
                      index=index)
        else:
            check("bounds", "可打印范围", True, "缺少盘信息或机型预设，跳过越界检查", skipped=True, index=index)

        # 5) 切片器自己的 warning_message
        wmsg = str(entry.get("warning_message") or "").strip()
        if wmsg and wmsg.lower() not in ("none", "success"):
            warnings.append(_finding("slicer_warning", prefix + "切片器报告了警告", wmsg[:500], plate=index))
            check("slicer_warning", "切片器警告", False, wmsg[:80], index=index)
        else:
            check("slicer_warning", "切片器警告", True, "无", index=index)

    # 6) 悬垂面无支撑（仅 STL）
    support_on = _truthy((process_cfg or {}).get("enable_support")) if process_cfg else None
    stats["support_enabled"] = support_on
    mp = Path(model_path) if model_path else None
    if mp is not None and mp.suffix.lower() == ".stl" and mp.is_file():
        oh = overhang_stats(mp)
        if oh.get("ok"):
            stats["overhang_mm2"] = oh["area_mm2"]
            if oh["area_mm2"] >= OVERHANG_MIN_MM2:
                if support_on:
                    check("overhang", "悬垂面", True, f"朝下悬垂面约 {oh['area_mm2']:g} mm²，工艺已开启支撑")
                else:
                    warnings.append(_finding(
                        "overhang_no_support", "检测到悬垂面但没开支撑",
                        f"模型朝下悬垂面（>45°）约 {oh['area_mm2']:g} mm²，当前工艺 enable_support=0（未开支撑），"
                        f"悬空处可能塌陷/拉丝。需要支撑时请在 overrides 里加 {{\"enable_support\": true}} 重切；"
                        f"若模型本身是免支撑/桥接设计（如 Benchy 测试船），可忽略此提示。"))
                    check("overhang", "悬垂面", False, f"约 {oh['area_mm2']:g} mm² 悬垂，未开支撑")
            else:
                check("overhang", "悬垂面", True, f"朝下悬垂面约 {oh['area_mm2']:g} mm²，无需提示")
        else:
            check("overhang", "悬垂面", True, "STL 解析失败，跳过", skipped=True)
    else:
        check("overhang", "悬垂面", True, "仅对 STL 模型检查悬垂面，跳过", skipped=True)

    # 7) 预计耗时
    st = job.get("stats") or {}
    sec = st.get("predicted_time_s")
    if isinstance(sec, (int, float)) and sec > LONG_PRINT_S:
        warnings.append(_finding("long_print", "预计打印时间较长",
                                 f"预计 {sec / 3600:.1f} 小时，起打前确认耗材余量、断电风险与打印板状态。"))
        check("duration", "预计耗时", False, f"{sec / 3600:.1f} 小时")
    elif isinstance(sec, (int, float)) and sec > 0:
        check("duration", "预计耗时", True, "正常")
    else:
        check("duration", "预计耗时", True, "无预计耗时数据", skipped=True)

    # 8) 耗材用量是否统计到
    if st.get("weight_g") in (None, 0) or not st.get("filaments"):
        warnings.append(_finding("no_filament_usage", "没有统计到耗材用量",
                                 "切片结果里缺少耗材克数，起打前自行确认耗材够用。"))
        check("filament_usage", "耗材用量", False, "未统计到")
    else:
        check("filament_usage", "耗材用量", True, f"共 {st.get('weight_g')} g")

    return {"ok": not errors, "errors": errors, "warnings": warnings, "checks": checks, "stats": stats}
