"""切片前同步打印机状态：从云引擎读实时状态 → 解析 AMS 槽位/喷嘴 → 与切片耗材核对。

原则：
  * 只有「引擎可用 + 打印机上报了状态」时才做核对；离线 / 没装引擎只记警告，不拦切片（切片是本地动作）。
  * 在线时：耗材材料（PLA/PETG/ABS…）对不上就算不一致；能按 AMS 实际装着的那一种材料自动挑到
    匹配预设时（auto_fix），由 workflow 改预设并记进「自动修正」；挑不到则交给调用方决定是否放弃。
  * 颜色不一致只作提示（BBL 通用预设本身不带固定颜色），不算错误。
"""
from __future__ import annotations

import json
import re
import time

from . import cloud

STATE_TEXT = {
    "IDLE": "空闲", "PREPARE": "准备中", "RUNNING": "打印中", "PAUSE": "已暂停",
    "FINISH": "已完成", "FAILED": "失败", "SLICING": "切片中", "UNKNOWN": "未知",
}


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def slot_label(slot: int) -> str:
    """0=A1, 1=A2, 2=A3, 3=A4, 4=B1 … 15=D4（与拓竹 Studio / 引擎一致）。"""
    if slot < 0:
        return "?"
    return f"{chr(65 + (slot // 4) % 4)}{slot % 4 + 1}" if slot < 16 else f"slot{slot}"


def _hex_color(raw) -> str | None:
    """'00AE42FF' / '#00AE42' → '#00AE42'。"""
    s = str(raw or "").strip()
    m = re.match(r"^#?([0-9a-fA-F]{6})", s)
    return f"#{m.group(1).upper()}" if m else None


def _color_close(a: str | None, b: str | None, tol: int = 8) -> bool | None:
    if not a or not b:
        return None

    def rgb(c: str):
        c = c.lstrip("#")
        return [int(c[i:i + 2], 16) for i in (0, 2, 4)]

    try:
        x, y = rgb(a), rgb(b)
    except ValueError:
        return None
    return max(abs(i - j) for i, j in zip(x, y)) <= tol


def norm_material(value) -> str:
    v = str(value or "").strip().upper().replace("_", "-")
    v = re.sub(r"\s+", " ", v)
    return v


def material_compatible(expected: str, actual: str) -> bool:
    """材料是否同类：PLA=PLA；PLA≠PLA-CF；PETG=PETG；空格/下划线/大小写不敏感。"""
    e, a = norm_material(expected), norm_material(actual)
    if not e or not a:
        return False
    return e == a


def _first(value):
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# 抓取 + 解析
# --------------------------------------------------------------------------- #

def parse_status(raw, *, printer_key: str = "", engine_printer: str = "") -> dict:
    """把引擎 get_status(format=json) 的原始状态整理成统一快照（解析容错，字段缺失不抛错）。"""
    root = raw if isinstance(raw, dict) else {}
    data = root.get("print") if isinstance(root.get("print"), dict) else root
    state = str(data.get("gcode_state") or "").strip().upper()
    trays: list[dict] = []
    ams = data.get("ams") if isinstance(data.get("ams"), dict) else {}
    for unit in ams.get("ams") or []:
        if not isinstance(unit, dict):
            continue
        try:
            uid = int(unit.get("id"))
        except (TypeError, ValueError):
            continue
        if uid < 0 or uid > 3:  # 只认 AMS A-D（AMS HT 不在 0..15 槽位里）
            continue
        for tray in unit.get("tray") or []:
            if not isinstance(tray, dict):
                continue
            try:
                tid = int(tray.get("id"))
            except (TypeError, ValueError):
                continue
            if tid < 0 or tid > 3:
                continue
            slot = uid * 4 + tid
            material = norm_material(tray.get("tray_type"))
            remain = tray.get("remain")
            try:
                remain = int(remain)
            except (TypeError, ValueError):
                remain = None
            trays.append({
                "slot": slot,
                "label": slot_label(slot),
                "material": material,
                "subtype": str(tray.get("tray_sub_brands") or "").strip(),
                "color": _hex_color(tray.get("tray_color")),
                "remain": remain,           # -1 = 不知道（非拓竹 RFID 卷）
                "loaded": bool(material),
            })
    trays.sort(key=lambda t: t["slot"])

    external: list[dict] = []
    for spool in data.get("vir_slot") or []:
        if not isinstance(spool, dict):
            continue
        sid = str(spool.get("id") or "")
        if sid in ("254", "255") and spool.get("tray_type"):
            external.append({
                "id": int(sid),
                "label": "外挂料盘（右）" if sid == "255" else "外挂料盘（左）",
                "material": norm_material(spool.get("tray_type")),
                "subtype": str(spool.get("tray_sub_brands") or "").strip(),
                "color": _hex_color(spool.get("tray_color")),
            })

    nozzles: list[float] = []
    dev = data.get("device") if isinstance(data.get("device"), dict) else {}
    info = ((dev.get("nozzle") or {}).get("info")) if isinstance(dev.get("nozzle"), dict) else None
    if isinstance(info, list):
        for item in info:
            d = _to_float(item.get("diameter")) if isinstance(item, dict) else None
            if d and d > 0:
                nozzles.append(round(d, 3))
    if not nozzles:
        nd = data.get("nozzle_diameter")
        for item in (nd if isinstance(nd, list) else [nd]):
            d = _to_float(item)
            if d and d > 0:
                nozzles.append(round(d, 3))
    nozzles.sort()

    alerts = []
    for a in (root.get("alerts") or data.get("alerts") or []):
        if isinstance(a, dict):
            alerts.append(str(a.get("message") or a.get("code") or a))
        elif a:
            alerts.append(str(a))

    online = bool(state and state != "UNKNOWN") or bool(trays) or bool(nozzles)
    return {
        "ok": online,
        "online": online,
        "printer": printer_key,
        "engine_printer": engine_printer,
        "state": state or "UNKNOWN",
        "state_text": STATE_TEXT.get(state or "UNKNOWN", state or "未知"),
        "nozzles": nozzles,
        "trays": trays,
        "external": external,
        "alerts": alerts,
        "fetched_at": now_text(),
    }


def _parse_status_text(text: str):
    """引擎 get_status 的 text 输出可能是纯 JSON，也可能带 'name: {...}' 前缀。"""
    s = (text or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:  # noqa: BLE001
        pass
    if "No status data available" in s or s.startswith("Error") or "## " in s:
        # 不是 JSON：看看能不能截出对象（例如前面带打印机名字前缀）
        pass
    a, b = s.find("{"), s.rfind("}")
    if 0 <= a < b:
        try:
            return json.loads(s[a:b + 1])
        except Exception:  # noqa: BLE001
            return None
    return None


def fetch_snapshot(cfg: dict, printer_key: str) -> dict:
    """调云引擎 get_status(format=json) 取实时快照。永不抛错，失败时返回 {ok: False, reason}。"""
    scfg = cfg.get("printer_sync") or {}
    if not scfg.get("enabled", True):
        return {"ok": False, "online": False, "skipped": True, "reason": "配置里 printer_sync.enabled=false",
                "printer": printer_key, "trays": [], "nozzles": [], "fetched_at": now_text()}
    printers = cfg.get("printers") or {}
    pconf = printers.get(printer_key) or {}
    eng_id = str(pconf.get("engine_id") or printer_key)
    base = {"printer": printer_key, "engine_printer": eng_id, "trays": [], "nozzles": [],
            "external": [], "alerts": [], "fetched_at": now_text()}
    timeout = float(scfg.get("engine_timeout_s") or 25)
    try:
        raw = cloud.Engine(cfg).call("get_status", {"printer": eng_id, "format": "json"}, timeout=timeout)
    except cloud.EngineError as exc:
        return {**base, "ok": False, "online": False, "reason": f"云引擎不可用：{exc}"[:400]}
    except Exception as exc:  # noqa: BLE001
        return {**base, "ok": False, "online": False, "reason": f"读取打印机状态失败：{exc}"[:400]}

    n = cloud.normalize_call(raw)
    if not n["ok"]:
        return {**base, "ok": False, "online": False, "reason": f"引擎返回错误：{(n['text'] or '未知错误')[:300]}"}
    sc = n.get("structured") if isinstance(n.get("structured"), dict) else None
    status = sc if (sc and ("gcode_state" in sc or "ams" in sc or "print" in sc)) else None
    if status is None:
        status = _parse_status_text(n["text"])
    if status is None and sc is not None:
        status = sc
    if not isinstance(status, dict):
        reason = "打印机没有上报状态（可能离线）；引擎返回：" + (n["text"] or "")[:200]
        return {**base, "ok": False, "online": False, "reason": reason}
    snap = parse_status(status, printer_key=printer_key, engine_printer=eng_id)
    if not snap["online"]:
        snap["ok"] = False
        snap["reason"] = "打印机状态为空（离线或尚未上报）"
    snap["_raw_keys"] = sorted(status.keys())[:30]
    return snap


# --------------------------------------------------------------------------- #
# 与切片设置核对
# --------------------------------------------------------------------------- #

def _expected_filament(fil_cfg: dict, preset_name: str) -> dict:
    material = norm_material(_first(fil_cfg.get("filament_type")))
    color = _hex_color(_first(fil_cfg.get("filament_colour")) or _first(fil_cfg.get("default_filament_colour")))
    return {"material": material, "color": color, "preset": preset_name}


def compare(
    snapshot: dict,
    *,
    fil_names: list[str],
    fil_cfgs: list[dict],
    machine_cfg: dict | None = None,
    ams_slot: int | None = None,
    ams_mapping: dict | None = None,
) -> dict:
    """把切片要用的耗材 / 喷嘴和打印机实时状态对齐。

    返回：
      ok            printer 在线且全部核对通过
      skipped       没同步到（离线/无引擎/未启用）——ok=False 但不算不一致
      mismatches    [{kind, filament?, title, detail, expected?, actual?, candidates?}]
      warnings      [{kind, title, detail}]
      filament_checks  每个耗材的核对明细（含选中的 AMS 槽位）
      ams_mapping   {"1": 槽位, ...}（1 基耗材编号 → 0 基 AMS 槽位；给 preflight / print 用）
    """
    if not snapshot or not snapshot.get("ok"):
        return {
            "ok": False, "skipped": True,
            "reason": snapshot.get("reason") if isinstance(snapshot, dict) else "未获取到打印机状态",
            "mismatches": [], "warnings": [], "filament_checks": [],
            "ams_mapping": {}, "nozzle": None, "checked_at": now_text(),
        }

    trays = snapshot.get("trays") or []
    loaded = [t for t in trays if t.get("loaded")]
    by_slot = {int(t["slot"]): t for t in trays}
    mismatches: list[dict] = []
    warnings: list[dict] = []
    checks: list[dict] = []
    mapping: dict[str, int] = {}

    explicit: dict[int, int] = {}
    if isinstance(ams_mapping, dict):
        for k, v in ams_mapping.items():
            try:
                explicit[int(k)] = int(v)
            except (TypeError, ValueError):
                continue
    if ams_slot is not None:
        try:
            explicit.setdefault(1, int(ams_slot))
        except (TypeError, ValueError):
            pass

    for i, (name, fcfg) in enumerate(zip(fil_names, fil_cfgs), start=1):
        exp = _expected_filament(fcfg, name)
        item = {"filament": i, "preset": name, "expected_material": exp["material"] or "?",
                "expected_color": exp["color"], "slot": None, "slot_label": None,
                "actual_material": None, "actual_subtype": None, "actual_color": None,
                "remain": None, "material_match": False, "color_match": None, "note": ""}
        chosen = None
        if i in explicit:
            slot = explicit[i]
            tray = by_slot.get(slot)
            if tray is None or not tray.get("loaded"):
                mismatches.append({
                    "kind": "explicit_slot_empty", "filament": i, "title": f"耗材 {i} 指定的 AMS 槽位是空的",
                    "detail": f"指定的槽位 {slot_label(slot)}（slot {slot}）没有装料；打印机当前已装：{_loaded_text(loaded)}",
                    "expected": name, "actual": None})
            elif not material_compatible(exp["material"], tray["material"]):
                mismatches.append({
                    "kind": "material_mismatch", "filament": i, "title": f"耗材 {i} 材料与指定的 AMS 槽位不一致",
                    "detail": f"切片预设要求 {exp['material']}，但 {tray['label']} 实际装的是 {tray['material']}",
                    "expected": exp["material"], "actual": tray["material"], "slot": slot})
            else:
                chosen = tray
        else:
            cands = [t for t in loaded if material_compatible(exp["material"], t["material"])]
            if not cands:
                mismatches.append({
                    "kind": "filament_missing", "filament": i,
                    "title": f"打印机上没有与耗材 {i}（{exp['material'] or name}）匹配的耗材",
                    "detail": f"切片要用 {exp['material'] or '?'}（预设：{name}），但 AMS 当前装着：{_loaded_text(loaded)}",
                    "expected": exp["material"], "actual": _loaded_text(loaded),
                    "candidates": [t["material"] for t in loaded]})
            else:
                # 多个匹配时：优先颜色接近（若预设带颜色）、再优先子类型名出现在预设名里、再取槽位号小的
                def _rank(t):
                    col = _color_close(exp["color"], t.get("color"))
                    sub = bool(t.get("subtype")) and t["subtype"].lower() in name.lower()
                    return (0 if col else 1, 0 if sub else 1, t["slot"])

                cands.sort(key=_rank)
                chosen = cands[0]
                if len(cands) > 1:
                    item["note"] = "多个槽位同材料，已选 " + chosen["label"] + "（候选：" + "、".join(
                        f"{t['label']}" for t in cands) + "）"
        if chosen is not None:
            mapping[str(i)] = int(chosen["slot"])
            cc = _color_close(exp["color"], chosen.get("color"))
            if cc is False:
                warnings.append({
                    "kind": "color_diff", "filament": i,
                    "title": f"耗材 {i} 颜色与预设默认色不同（仅提示）",
                    "detail": f"AMS {chosen['label']} 是 {chosen.get('color') or '未知色'}，预设默认色 {exp['color']}；"
                              f"切片文件里的耗材颜色会按 AMS 实际颜色用于预览，不影响材料/温度设置。"})
            remain = chosen.get("remain")
            if isinstance(remain, int) and 0 <= remain <= 10:
                warnings.append({
                    "kind": "low_filament", "filament": i,
                    "title": f"耗材 {i} 所在 AMS {chosen['label']} 余量仅 {remain}%",
                    "detail": "余量偏低，起打前请确认够用（尤其多盘/大件）。"})
            item.update({
                "slot": int(chosen["slot"]), "slot_label": chosen["label"],
                "actual_material": chosen["material"], "actual_subtype": chosen.get("subtype") or "",
                "actual_color": chosen.get("color"), "remain": chosen.get("remain"),
                "material_match": True, "color_match": cc,
            })
        checks.append(item)

    # 喷嘴
    nozzle_info = None
    expected_nozzles = []
    if machine_cfg:
        raw_nd = machine_cfg.get("nozzle_diameter")
        for x in (raw_nd if isinstance(raw_nd, list) else [raw_nd]):
            f = _to_float(x)
            if f and f > 0:
                expected_nozzles.append(round(f, 3))
        expected_nozzles.sort()
    reported = sorted(float(x) for x in (snapshot.get("nozzles") or []))
    if reported and expected_nozzles:
        same = len(reported) == len(expected_nozzles) and all(
            abs(a - b) <= 0.001 for a, b in zip(reported, expected_nozzles))
        nozzle_info = {"reported": reported, "expected": expected_nozzles, "match": same}
        if not same:
            mismatches.append({
                "kind": "nozzle_mismatch", "title": "打印机喷嘴直径与切片机型预设不一致",
                "detail": f"打印机报告喷嘴 {', '.join(f'{x:g}mm' for x in reported)}，"
                          f"机型预设要求 {', '.join(f'{x:g}mm' for x in expected_nozzles)}",
                "expected": expected_nozzles, "actual": reported})
    elif not reported:
        warnings.append({"kind": "nozzle_unknown", "title": "打印机未报告喷嘴直径",
                         "detail": "已按机型预设核对耗材，喷嘴规格未核对。"})

    return {
        "ok": not mismatches,
        "skipped": False,
        "reason": "",
        "mismatches": mismatches,
        "warnings": warnings,
        "filament_checks": checks,
        "ams_mapping": mapping,
        "nozzle": nozzle_info,
        "checked_at": now_text(),
    }


def _loaded_text(loaded: list[dict]) -> str:
    if not loaded:
        return "所有 AMS 槽位都是空的"
    return "、".join(f"{t['label']} {t['material']}" + (f"（{t['subtype']}）" if t.get("subtype") else "")
                     for t in loaded)


# --------------------------------------------------------------------------- #
# 材料不一致时：按 AMS 实际材料挑一个本机有的耗材预设
# --------------------------------------------------------------------------- #

def find_preset_for_material(lib, pconf: dict, material: str, subtype_hint: str = "") -> str | None:
    """在 Bambu Studio 预设里找与 material（如 PETG）匹配、且适配该打印机/喷嘴的耗材预设。"""
    model = str(pconf.get("model") or "").strip()
    if not model or not material:
        return None
    want = norm_material(material)
    default_preset = str(pconf.get("filament_preset") or "")
    default_nozzle = re.search(r"(\d(?:\.\d)?)\s*nozzle", default_preset)
    want_nozzle = default_nozzle.group(1) if default_nozzle else None
    tag = f"@BBL {model}"
    scored: list[tuple[int, int, str]] = []
    hint = (subtype_hint or "").strip().lower()
    for name in lib.list("filament"):
        low = name.lower()
        idx = low.find(tag.lower())
        if idx < 0:
            continue
        after = name[idx + len(tag):]
        if after and not after.startswith(" "):
            continue  # 排除 @BBL A1M 这类同前缀机型
        m = re.search(r"(\d(?:\.\d)?)\s*nozzle", name)
        nozzle = m.group(1) if m else None
        if want_nozzle and nozzle != want_nozzle:
            continue
        if not want_nozzle and nozzle:
            continue
        try:
            cfg = lib.resolve("filament", name)
        except Exception:  # noqa: BLE001
            continue
        if not material_compatible(_first(cfg.get("filament_type")), want):
            continue
        score = 0
        if name.startswith("Bambu "):
            score += 4
        if hint and hint in low:
            score += 3
        elif not hint and want in name.upper():
            score += 1
        if "generic" in low:
            score += 0
        elif not name.startswith("Bambu ") and "generic" not in low:
            score += 2
        scored.append((-score, len(name), name))
    if not scored:
        return None
    scored.sort()
    return scored[0][2]


def summarize_for_job(snapshot: dict, comparison: dict) -> dict:
    """落盘到 job.json 的同步记录（剪掉用不到的大字段）。"""
    snap = snapshot or {}
    out = {
        "fetched_at": snap.get("fetched_at") or now_text(),
        "online": bool(snap.get("online")),
        "state": snap.get("state"),
        "state_text": snap.get("state_text"),
        "nozzles": snap.get("nozzles") or [],
        "trays": [{"slot": t["slot"], "label": t["label"], "material": t["material"],
                   "subtype": t.get("subtype") or "", "color": t.get("color"),
                   "remain": t.get("remain"), "loaded": bool(t.get("loaded"))}
                  for t in (snap.get("trays") or [])],
        "external": snap.get("external") or [],
        "alerts": snap.get("alerts") or [],
    }
    if not snap.get("ok"):
        out["reason"] = snap.get("reason") or "未同步到打印机状态"
        out["skipped"] = True
        return out
    comp = comparison or {}
    out.update({
        "ok": bool(comp.get("ok")),
        "skipped": bool(comp.get("skipped")),
        "reason": comp.get("reason") or "",
        "checked_at": comp.get("checked_at"),
        "mismatches": comp.get("mismatches") or [],
        "warnings": comp.get("warnings") or [],
        "filament_checks": comp.get("filament_checks") or [],
        "ams_mapping": comp.get("ams_mapping") or {},
        "nozzle": comp.get("nozzle"),
    })
    return out
