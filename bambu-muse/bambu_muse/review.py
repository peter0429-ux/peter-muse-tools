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
from pathlib import Path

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
    candidates = [
        f"Metadata/plate_{plate}.png",
        f"Metadata/plate_no_light_{plate}.png",
        f"Metadata/top_{plate}.png",
    ]
    try:
        with zipfile.ZipFile(src) as zf:
            names = set(zf.namelist())
            pick = next((n for n in candidates if n in names), None)
            if pick is None:
                pick = next((n for n in sorted(names)
                             if re.fullmatch(r"Metadata/plate_\d+\.png", n)), None)
            if pick is None:
                return None
            data = zf.read(pick)
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        out.write_bytes(data)
        return out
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

def _stl_triangles(path: Path):
    data = path.read_bytes()
    if len(data) >= 84:
        n = struct.unpack_from("<I", data, 80)[0]
        if n and 84 + n * 50 <= len(data):
            tris = []
            off = 84
            for _ in range(n):
                vals = struct.unpack_from("<12f", data, off)
                tris.append(((vals[3], vals[4], vals[5]), (vals[6], vals[7], vals[8]), (vals[9], vals[10], vals[11])))
                off += 50
            return tris
    text = data.decode("utf-8", errors="replace")
    tris = []
    cur: list[tuple[float, float, float]] = []
    for m in re.finditer(r"vertex\s+(-?\d*\.?\d+(?:[eE][-+]?\d+)?)\s+(-?\d*\.?\d+(?:[eE][-+]?\d+)?)\s+(-?\d*\.?\d+(?:[eE][-+]?\d+)?)", text):
        cur.append((float(m.group(1)), float(m.group(2)), float(m.group(3))))
        if len(cur) == 3:
            tris.append((cur[0], cur[1], cur[2]))
            cur = []
    return tris


def overhang_stats(path: str | Path, *, bed_tol: float = 0.5, max_angle_cos: float = 0.7071) -> dict:
    """统计朝下悬垂面（与竖直方向夹角 > 45°、且不贴在热床上）的总面积 mm²。"""
    p = Path(path)
    if not p.is_file() or p.suffix.lower() != ".stl":
        return {"ok": False, "reason": "只对 STL 做悬垂面统计"}
    try:
        tris = _stl_triangles(p)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"STL 解析失败：{exc}"}
    area = 0.0
    faces = 0
    zmin, zmax = math.inf, -math.inf
    for a, b, c in tris:
        zmin = min(zmin, a[2], b[2], c[2])
        zmax = max(zmax, a[2], b[2], c[2])
        ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
        vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        mag = math.sqrt(nx * nx + ny * ny + nz * nz)
        if mag <= 1e-12:
            continue
        nz /= mag
        if nz > -max_angle_cos:
            continue
        if max(a[2], b[2], c[2]) <= bed_tol or min(a[2], b[2], c[2]) <= bed_tol:
            continue  # 贴床的底面 / 贴床的底边倒角不算
        area += 0.5 * mag
        faces += 1
    return {"ok": True, "area_mm2": round(area, 1), "faces": faces, "triangles": len(tris),
            "z_min": round(zmin, 2) if tris else None, "z_max": round(zmax, 2) if tris else None}


# --------------------------------------------------------------------------- #
# 综合检查
# --------------------------------------------------------------------------- #

def _finding(fid: str, title: str, detail: str, **extra) -> dict:
    return {"id": fid, "title": title, "detail": detail, **extra}


def inspect(job: dict, job_dir: str | Path, *, machine_cfg: dict | None = None,
            process_cfg: dict | None = None, model_path: str | Path | None = None) -> dict:
    """审查一次切片：返回 {ok, errors, warnings, checks, stats}。"""
    jdir = Path(job_dir)
    settings = job.get("settings") or {}
    plate = int(settings.get("plate") or 1)
    errors: list[dict] = []
    warnings: list[dict] = []
    checks: list[dict] = []
    stats: dict = {}

    def check(cid: str, label: str, ok: bool, detail: str, skipped: bool = False) -> None:
        checks.append({"id": cid, "label": label, "ok": bool(ok), "detail": detail, "skipped": skipped})

    # 1) 产物与 G-code
    art = job.get("artifacts") or {}
    g3mf = jdir / str(art.get("gcode_3mf") or "")
    has_gcode = False
    if g3mf.is_file():
        try:
            with zipfile.ZipFile(g3mf) as zf:
                has_gcode = any(n.startswith(f"Metadata/plate_{plate}") and n.endswith(".gcode")
                                for n in zf.namelist()) or any(
                    n.startswith("Metadata/plate_") and n.endswith(".gcode") for n in zf.namelist())
        except (OSError, zipfile.BadZipFile):
            has_gcode = False
    if has_gcode:
        check("gcode", "G-code 产物", True, "已生成盘 G-code")
    else:
        errors.append(_finding("missing_gcode", "没有生成可打印的 G-code", "切片产物缺失或不含盘 G-code，无法起打。"))
        check("gcode", "G-code 产物", False, "缺失")
        return {"ok": False, "errors": errors, "warnings": warnings, "checks": checks, "stats": stats}

    # 2) result.json 里的盘信息
    result: dict = {}
    rp = jdir / "result.json"
    if rp.is_file():
        try:
            result = json.loads(rp.read_text(encoding="utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            result = {}
    plates = result.get("sliced_plates") or []
    plate_entry = next((p for p in plates if int(p.get("id", 0) or 0) == plate), plates[0] if plates else None)

    # 3) 空盘
    objects = (plate_entry or {}).get("objects") or []
    stats["objects"] = len(objects)
    if not objects:
        errors.append(_finding("empty_plate", "这一盘没有模型", "切片结果里找不到任何模型，检查模型/盘号是否正确。"))
        check("plate", "盘面内容", False, "无模型")
    else:
        names = "、".join(str(o.get("name") or "?") for o in objects[:4])
        check("plate", "盘面内容", True, f"{len(objects)} 个模型（{names}）")

    # 4) 越界 / 超高（按机型预设的 printable_area）
    limits = printable_limits(machine_cfg)
    if plate_entry and objects and limits:
        outside: list[str] = []
        too_tall: list[str] = []
        for o in objects:
            bb = o.get("bbox") or {}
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
        if outside:
            errors.append(_finding("outside_bed", "模型超出可打印区域",
                                   "；".join(outside[:3]) + ("…" if len(outside) > 3 else ""), auto_fix="arrange"))
            check("bounds", "可打印范围", False, "有模型越界")
        elif too_tall:
            errors.append(_finding("too_tall", "模型高度超过机型上限", "；".join(too_tall[:3])))
            check("bounds", "可打印范围", False, "超高")
        elif not too_tall:
            # 是否有越界都被上一分支处理；这里只剩越界+超高同时存在时补记超高
            check("bounds", "可打印范围", True, f"全部在 X {limits['x_min']:g}~{limits['x_max']:g} × "
                                                f"Y {limits['y_min']:g}~{limits['y_max']:g} × Z {limits['z_max']:g} mm 内")
        if outside and too_tall:
            errors.append(_finding("too_tall", "模型高度超过机型上限", "；".join(too_tall[:3])))
    else:
        check("bounds", "可打印范围", True, "缺少盘信息或机型预设，跳过越界检查", skipped=True)

    # 5) 切片器自己的 warning_message
    wmsg = str((plate_entry or {}).get("warning_message") or "").strip()
    if wmsg and wmsg.lower() not in ("none", "success"):
        warnings.append(_finding("slicer_warning", "切片器报告了警告", wmsg[:500]))
        check("slicer_warning", "切片器警告", False, wmsg[:80])
    else:
        check("slicer_warning", "切片器警告", True, "无")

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
