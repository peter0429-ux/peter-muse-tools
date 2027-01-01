"""切片前同步打印机状态：从云引擎读实时状态 → 解析 AMS 槽位 / 外挂料盘 / 喷嘴 → 与切片耗材核对。

原则：
  * 只有「引擎可用 + 打印机上报了状态」时才做核对；离线 / 没装引擎只记警告，不拦切片（切片是本地动作）。
  * 在线时：耗材材料（PLA/PETG/ABS…）对不上就算不一致；能按打印机实际装着的那一种材料自动挑到
    匹配预设时（auto_fix），由 workflow 改预设并记进「自动修正」；挑不到则交给调用方决定是否放弃。
  * 槽位来源有两类：AMS 的 A1–D4（slot 0–15）和外挂料盘（slot 254/255：单喷嘴机型的 254；
    双喷嘴机型 254=左/副喷嘴、255=右/主喷嘴）。外挂料盘按拓竹状态里的 vir_slot（X/H/P2 系列）
    和 vt_tray（A1/P1 系列）读取；AMS 与外挂同材料时优先用 AMS，指定槽位或颜色更接近时可指向外挂。
  * 颜色不一致只作提示（BBL 通用预设本身不带固定颜色），不算错误。
  * 品牌/型号核对（v0.5.0）：槽位上报的 filament_id（tray_info_idx）与切片预设的 filament_id
    都可见且不相等 → 不一致（拦截）；任一方没上报（如外挂料盘常常没填品牌）则跳过这一项，
    改由喷嘴温度范围兜底。
  * 喷嘴流量类型与挤出机归属（v0.6.0）：拓竹双喷嘴机型（X2D/H2D）左右喷嘴可能一个标准流量、
    一个高流量，且外挂料盘 254=左喷嘴 / 255=右喷嘴。状态里的 device.nozzle.info[].type（如
    HS01=标准、HH01=高流量、HU01=TPU 高流量）会解析成 nozzle_units；切片前把打印机实际的
    nozzle_volume_type 写进机型配置，并按耗材所在槽位生成 filament_map（1=左，2=右），
    否则打印机发现切片文件的喷嘴/流量和实际不一致会暂停（错误码 05FE_803C）。核对项里新增
    nozzle_flow_mismatch 与 extruder_mismatch，auto_fix 会自动对齐并记入 changes。
  * 喷嘴温度范围不参与核对（v0.5.1 起去掉）：实测同一卷料在打印机「编辑耗材」里设的
    nozzle_temp_min/max 与 Studio 预设的 nozzle_temperature_range_* 经常不同（例如大简 PETG HF
    打印机 220–270℃、预设 230–270℃），而且不同品牌预设温度常常一样，拿温度拦切片会误伤；
    所以这些字段只解析出来供状态/卡片展示，不再拦截、不产生警告，选预设也不再按温度加分。
"""
from __future__ import annotations

import json
import re
import time

from . import cloud

EXTERNAL_LEFT = 254
EXTERNAL_RIGHT = 255
EXTERNAL_IDS = (EXTERNAL_LEFT, EXTERNAL_RIGHT)
_DUAL_MODELS = ("X2D", "H2D", "H2C")

STATE_TEXT = {
    "IDLE": "空闲", "PREPARE": "准备中", "RUNNING": "打印中", "PAUSE": "已暂停",
    "FINISH": "已完成", "FAILED": "失败", "SLICING": "切片中", "UNKNOWN": "未知",
}


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def is_external(slot) -> bool:
    try:
        return int(slot) in EXTERNAL_IDS
    except (TypeError, ValueError):
        return False


def is_dual_model(model) -> bool:
    m = str(model or "").upper()
    return any(x in m for x in _DUAL_MODELS)


def external_label(slot: int, dual: bool | None = None) -> str:
    """外挂料盘显示名：单喷嘴机型只有一个外挂（254）；双喷嘴 254=左/副、255=右/主。"""
    if int(slot) == EXTERNAL_RIGHT:
        return "外挂料盘（右）"
    return "外挂料盘（左）" if dual else "外挂料盘"


def slot_label(slot: int, dual: bool | None = None) -> str:
    """0=A1, 1=A2, 2=A3, 3=A4, 4=B1 … 15=D4；254/255=外挂料盘（与拓竹 Studio / 引擎一致）。"""
    if slot < 0:
        return "?"
    if is_external(slot):
        return external_label(int(slot), dual)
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

def _remain_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _temp_int(value):
    """温度字段：220 / "220" / 220.0 → 220；0、空、非法 → None。"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return int(round(f)) if f > 0 else None


_STD_FILAMENT_ID = re.compile(r"^GF[A-Z0-9]{2,}$")


def _filament_id(obj: dict) -> str | None:
    """耗材/预设的 filament_id：状态里常见字段是 tray_info_idx（AMS / vir_slot / vt_tray），
    有的引擎/预设会直接叫 filament_id。空值、0 等占位符视为没上报。"""
    if not isinstance(obj, dict):
        return None
    for key in ("filament_id", "tray_info_idx"):
        v = str(_first(obj.get(key)) or "").strip()
        if v and v.lower() not in ("0", "none", "null", "unknown", "empty"):
            return v.upper()
    return None


def filament_id_compatible(expected, actual) -> bool | None:
    """预设 filament_id 与槽位上报的 filament_id 是否一致。

    True=一致；False=不一致（两方都是拓竹标准编号 GFxx… 或编号不同且可比）；
    None=无法比较（任一方没上报，或自定义预设用的是本机生成的编号，与打印机上报的编号不可比）。
    """
    e, a = str(expected or "").strip().upper(), str(actual or "").strip().upper()
    if not e or not a:
        return None
    if e == a:
        return True
    if not (_STD_FILAMENT_ID.match(e) and _STD_FILAMENT_ID.match(a)):
        return None
    return False


def _spool_temps(obj: dict) -> tuple[int | None, int | None]:
    """打印机上报的耗材喷嘴温度范围（MQTT: nozzle_temp_min / nozzle_temp_max）。"""
    if not isinstance(obj, dict):
        return None, None
    return _temp_int(obj.get("nozzle_temp_min")), _temp_int(obj.get("nozzle_temp_max"))


_FLOW_ALIASES = {
    "standard": "standard", "std": "standard", "s": "standard", "标准": "standard", "普通": "standard",
    "high_flow": "high_flow", "highflow": "high_flow", "high flow": "high_flow", "high-flow": "high_flow",
    "hf": "high_flow", "h": "high_flow", "高流量": "high_flow",
    "tpu_high_flow": "tpu_high_flow", "tpu high flow": "tpu_high_flow", "tpu_highflow": "tpu_high_flow",
    "tpu高流量": "tpu_high_flow", "u": "tpu_high_flow",
    "e3d_high_flow": "e3d_high_flow", "e3d high flow": "e3d_high_flow", "e3d高流量": "e3d_high_flow",
}
FLOW_LABELS = {"standard": "标准", "high_flow": "高流量", "tpu_high_flow": "TPU 高流量", "e3d_high_flow": "E3D 高流量"}
# 双喷嘴机型（X2D/H2D）：Studio 数组 index 0=左主喷嘴（extruder 1）、index 1=右辅助喷嘴（extruder 2）。
# MQTT physical id 与 Studio 相反：1=左、0=右，解析时必须重排，不能按 id 升序直接当左右。
SIDE_LABELS = {"left": "左主喷嘴", "right": "右辅助喷嘴", "main": "喷嘴"}
FLOW_TO_BAMBU = {"standard": "Standard", "high_flow": "High Flow",
                 "tpu_high_flow": "TPU High Flow", "e3d_high_flow": "E3D High Flow"}
_NOZZLE_FLOW_CODE = {"s": "standard", "a": "standard", "x": "standard",
                     "h": "high_flow", "e": "high_flow", "u": "tpu_high_flow"}
_ENCODED_NOZZLE = re.compile(r"^h([shueax])[0-9a-z]{2}(?:-[0-9.]+)?$")


def normalize_flow(value) -> str | None:
    """把各种写法的喷嘴流量类型归一成 standard / high_flow / tpu_high_flow / e3d_high_flow。

    支持：'High Flow' / 'high_flow' / '标准' / '高流量'，以及拓竹固件编码的喷嘴型号
    （HS01=标准硬化钢、HH01=高流量硬化钢、HU01=TPU 高流量，'HS00-0.4' 等同理）。
    解析不出（例如 'hardened_steel' 这种只有材质的信息）返回 None。
    """
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    if s in _FLOW_ALIASES:
        return _FLOW_ALIASES[s]
    m = _ENCODED_NOZZLE.match(s)
    if m:
        return _NOZZLE_FLOW_CODE.get(m.group(1))
    return None


def flow_label(flow) -> str:
    f = normalize_flow(flow)
    return FLOW_LABELS.get(f, "未知") if f else "未知"


def side_label(side) -> str:
    return SIDE_LABELS.get(str(side or ""), "喷嘴")


def nozzle_summary(units, nozzles=None) -> str:
    """喷嘴速览（中文、按打印机实际左右）："左主喷嘴 0.4mm 标准 · 右辅助喷嘴 0.4mm 高流量"。"""
    parts: list[str] = []
    for u in units or []:
        if not isinstance(u, dict):
            continue
        d = u.get("diameter")
        dtxt = f"{float(d):g}mm" if isinstance(d, (int, float)) and d else "?"
        flow = normalize_flow(u.get("flow"))
        ftxt = f" {FLOW_LABELS.get(flow, flow)}" if flow else ""
        parts.append(f"{side_label(u.get('side'))} {dtxt}{ftxt}")
    if parts:
        return " · ".join(parts)
    ns = [x for x in (nozzles or []) if isinstance(x, (int, float))]
    return " + ".join(f"{x:g}" for x in ns) + " mm" if ns else ""


def correct_engine_nozzle_text(text: str, snapshot: dict) -> str:
    """把引擎 markdown 的 **Nozzles:** 段替换为按 physical id（1=左、0=右）解析的说明。
    这样状态、卡片与切片使用的左右顺序始终一致。
    """
    s = str(text or "")
    if "**Nozzles:**" not in s:
        return s
    units = (snapshot or {}).get("nozzle_units") or []
    if not units:
        return s
    lines = s.split("\n")
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        if lines[i].strip() == "**Nozzles:**":
            out.append("**Nozzles (bambu-muse 按打印机实际左右校正):**")
            for u in units:
                d = u.get("diameter")
                dtxt = f"{float(d):g} mm" if isinstance(d, (int, float)) and d else "unknown size"
                flow = normalize_flow(u.get("flow"))
                ftxt = f", {FLOW_LABELS.get(flow, flow)}" if flow else ""
                out.append(f"- {side_label(u.get('side'))}（extruder {u.get('extruder')}）: {dtxt}{ftxt}")
            i += 1
            while i < n and lines[i].startswith("- "):
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _nozzle_units_from(data: dict, dev: dict, dual: bool) -> list[dict]:
    """解析 device.nozzle.info（或回退 nozzle_diameter）→ 每个喷嘴/挤出机的直径与流量类型。

    列表顺序对应 Studio 挤出机：双喷嘴机型 index 0 = 左（extruder 1）、index 1 = 右（extruder 2）。
    打印机 MQTT 编号与 Studio 相反：physical id 1=左、0=右（physical_extruder_map=["1","0"]），
    因此必须先按 physical id 重排，不能直接按 info 数组或 id 升序当左右。
    """
    nozzle = dev.get("nozzle") if isinstance(dev.get("nozzle"), dict) else {}
    raw_info = nozzle.get("info")
    items: list[dict] = []
    if isinstance(raw_info, list):
        numbered = []
        for pos, raw in enumerate(raw_info):
            if not isinstance(raw, dict):
                continue
            try:
                key = int(str(raw.get("id")).strip())
            except (TypeError, ValueError):
                key = 1000 + pos
            numbered.append((key, pos, raw))
        # X2D/H2D 的 physical id：1=左，0=右；Studio 数组顺序则是左、右。
        if dual:
            numbered.sort(key=lambda x: (0, 1 - x[0], x[1]) if x[0] in (0, 1) else (1, x[0], x[1]))
        else:
            numbered.sort(key=lambda x: (x[0], x[1]))
        for physical_id, _, raw in numbered:
            d = _to_float(raw.get("diameter"))
            fid_raw = "" if raw.get("id") is None else str(raw.get("id")).strip()
            if d is None:
                m = re.search(r"-([0-9.]+)$", fid_raw)
                d = _to_float(m.group(1)) if m else None
            flow = None
            for k in ("flow_type", "nozzle_flow_type", "volume_type", "nozzle_volume_type", "flow"):
                flow = normalize_flow(raw.get(k))
                if flow:
                    break
            if not flow:
                flow = normalize_flow(raw.get("type"))
            if not flow:
                flow = normalize_flow(fid_raw)
            items.append({"diameter": round(d, 3) if d and d > 0 else None,
                          "flow": flow,
                          "type": str(raw.get("type") or ""),
                          "physical_id": physical_id if physical_id < 1000 else None,
                          "raw_id": fid_raw})
    if not items:
        nd = data.get("nozzle_diameter")
        for raw_d in (nd if isinstance(nd, list) else [nd]):
            d = _to_float(raw_d)
            if d and d > 0:
                items.append({"diameter": round(d, 3), "flow": None, "type": "", "raw_id": ""})
    units: list[dict] = []
    for i, it in enumerate(items):
        ex = i + 1 if (dual or len(items) > 1) else 1
        side = ("left", "right")[i] if (dual or len(items) > 1) and i < 2 else ("main" if i == 0 else f"nozzle{i + 1}")
        units.append({"extruder": ex, "side": side, "side_label": SIDE_LABELS.get(side, "喷嘴"),
                      "diameter": it.get("diameter"),
                      "flow": it.get("flow"), "type": it.get("type") or "",
                      "physical_id": it.get("physical_id"), "raw_id": it.get("raw_id") or ""})
    return units


def _machine_flows(machine_cfg: dict | None, count: int) -> list[str]:
    """机型配置里实际会用的每挤出机流量类型（nozzle_volume_type → default_nozzle_volume_type → 标准）。"""
    cfg = machine_cfg if isinstance(machine_cfg, dict) else {}
    raw = cfg.get("nozzle_volume_type")
    if not isinstance(raw, (list, tuple)):
        raw = cfg.get("default_nozzle_volume_type")
    if not isinstance(raw, (list, tuple)):
        raw = [raw] if raw else []
    out: list[str] = []
    for v in raw:
        out.append(normalize_flow(v) or "standard")
    while len(out) < count:
        out.append("standard")
    return out[:count]


def _machine_filament_map(machine_cfg: dict | None, count: int) -> list[int]:
    """机型配置里的 filament_map（耗材 i → 挤出机 1/2）；缺省按 master_extruder_id（默认 1=左）。"""
    cfg = machine_cfg if isinstance(machine_cfg, dict) else {}
    mst = cfg.get("master_extruder_id")
    if isinstance(mst, (list, tuple)):
        mst = mst[0] if mst else None
    master = 2 if str(mst or "").strip() == "2" else 1
    raw = cfg.get("filament_map")
    vals: list[int] = []
    for v in (raw if isinstance(raw, (list, tuple)) else [raw] if raw not in (None, "") else []):
        try:
            n = int(v)
        except (TypeError, ValueError):
            n = master
        vals.append(n if n in (1, 2) else master)
    if not vals:
        vals = [master]
    while len(vals) < count:
        vals.append(vals[-1] if vals else master)
    return vals[:count]


def ams_unit_extruder_map(machine_cfg: dict | None) -> dict[int, int]:
    """从机型配置 extruder_ams_count 解析 AMS 单元 → 挤出机（1/2）：格式如 ["0#1|1#0", "2#1"]。"""
    cfg = machine_cfg if isinstance(machine_cfg, dict) else {}
    raw = cfg.get("extruder_ams_count")
    out: dict[int, int] = {}
    if not isinstance(raw, (list, tuple)):
        return out
    for idx, spec in enumerate(raw):
        for part in str(spec or "").split("|"):
            if "#" not in part:
                continue
            a, _, b = part.partition("#")
            try:
                unit, cnt = int(a), int(b)
            except ValueError:
                continue
            if cnt > 0 and unit not in out:
                out[unit] = idx + 1
    return out


def slot_extruder(slot, machine_cfg: dict | None = None, dual: bool = True) -> int:
    """槽位对应的挤出机：外挂 254=左(1)、255=右(2)；AMS 槽位按 extruder_ams_count 或默认 1（左）。"""
    if not dual:
        return 1
    try:
        s = int(slot)
    except (TypeError, ValueError):
        return 1
    if s == EXTERNAL_RIGHT:
        return 2
    if s == EXTERNAL_LEFT:
        return 1
    unit = s // 4
    return ams_unit_extruder_map(machine_cfg).get(unit, 1)


def plan_machine_alignment(snapshot: dict, machine_cfg: dict | None, ams_mapping: dict | None,
                           filament_count: int = 0) -> dict:
    """按打印机实际喷嘴流量与耗材槽位，给出切片时机型配置应覆盖的值。

    返回 {"overrides": {...}, "nozzle_volume_type": ["High Flow", "Standard"], "filament_map": [1],
          "flows": ["high_flow", "standard"], "extruders": [{"filament": 1, "slot": 254, "extruder": 1, "side": "left"}]}
    overrides 只包含与现有 machine_cfg 不一致的键（可直接传给 slicer.slice_model 的 machine_overrides）。
    """
    snap = snapshot or {}
    units = snap.get("nozzle_units") or []
    dual = bool(snap.get("dual_extruder")) or len(units) >= 2
    cur_flows = _machine_flows(machine_cfg, 2 if dual else 1)
    flows = list(cur_flows)
    if dual and units:
        for i in range(min(2, len(units))):
            f = normalize_flow(units[i].get("flow"))
            if f:
                flows[i] = f
    overrides: dict = {}
    if dual and flows != cur_flows:
        nvt = [FLOW_TO_BAMBU.get(f, "Standard") for f in flows]
        overrides["nozzle_volume_type"] = nvt
        overrides["default_nozzle_volume_type"] = nvt
    mp = {str(k): int(v) for k, v in (ams_mapping or {}).items() if str(k).isdigit()}
    count = max([filament_count] + [int(k) for k in mp] + [0])
    want_map = _machine_filament_map(machine_cfg, count)
    extruders: list[dict] = []
    new_map: list[int] = []
    for i in range(1, count + 1):
        slot = mp.get(str(i))
        ex = slot_extruder(slot, machine_cfg, dual) if slot is not None else (want_map[i - 1] if i - 1 < len(want_map) else 1)
        new_map.append(ex)
        unit = units[ex - 1] if 0 < ex <= len(units) else {}
        extruders.append({"filament": i, "slot": slot, "extruder": ex,
                          "side": unit.get("side") or ("left" if ex == 1 else "right"),
                          "flow": normalize_flow(unit.get("flow")) or (flows[ex - 1] if ex - 1 < len(flows) else "standard")})
    if count and new_map != want_map[:count]:
        # Studio --load-settings 的向量字段要求字符串数组；整数 [2] 会被判为预设格式非法。
        overrides["filament_map"] = [str(v) for v in new_map]
        overrides["filament_map_mode"] = "Manual"
    return {"overrides": overrides,
            "nozzle_volume_type": [FLOW_TO_BAMBU.get(f, "Standard") for f in flows],
            "default_nozzle_volume_type": [FLOW_TO_BAMBU.get(f, "Standard") for f in flows],
            "filament_map": new_map, "flows": flows, "extruders": extruders, "dual": dual}


def _preset_temp_range(fil_cfg: dict):
    """耗材预设的喷嘴温度范围 [low, high]（nozzle_temperature_range_low/high）。"""
    if not isinstance(fil_cfg, dict):
        return None
    lo = _to_float(_first(fil_cfg.get("nozzle_temperature_range_low")))
    hi = _to_float(_first(fil_cfg.get("nozzle_temperature_range_high")))
    if lo and hi and 100 <= lo <= hi <= 400:
        return [int(round(lo)), int(round(hi))]
    return None


def parse_status(raw, *, printer_key: str = "", engine_printer: str = "", model: str = "") -> dict:
    """把引擎 get_status(format=json) 的原始状态整理成统一快照（解析容错，字段缺失不抛错）。

    trays     AMS 槽位（A1–D4，slot 0–15）
    external  外挂料盘（slot 254/255；vir_slot 优先，vt_tray 兜底）
    """
    root = raw if isinstance(raw, dict) else {}
    data = root.get("print") if isinstance(root.get("print"), dict) else root
    dual = is_dual_model(data.get("printer_model") or model)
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
            tmin, tmax = _spool_temps(tray)
            trays.append({
                "slot": slot,
                "label": slot_label(slot),
                "material": material,
                "subtype": str(tray.get("tray_sub_brands") or "").strip(),
                "filament_id": _filament_id(tray),
                "color": _hex_color(tray.get("tray_color")),
                "remain": _remain_int(tray.get("remain")),   # -1 = 不知道（非拓竹 RFID 卷）
                "temp_min": tmin, "temp_max": tmax,          # 打印机上给该槽位设置的喷嘴温度范围
                "loaded": bool(material),
                "external": False,
            })
    trays.sort(key=lambda t: t["slot"])

    def _ext(slot: int, spool: dict, source: str) -> dict:
        material = norm_material(spool.get("tray_type"))
        tmin, tmax = _spool_temps(spool)
        rem = _remain_int(spool.get("remain"))
        if rem is not None and rem <= 0:
            rem = None      # 外挂料盘不报余量（常上报 0 / -1）→ 当未知，不能误报成 0%
        return {
            "slot": int(slot),
            "label": external_label(slot, dual),
            "material": material,
            "subtype": str(spool.get("tray_sub_brands") or "").strip(),
            "filament_id": _filament_id(spool),
            "color": _hex_color(spool.get("tray_color")),
            "remain": rem,
            "temp_min": tmin, "temp_max": tmax,
            "loaded": bool(material),
            "external": True,
            "source": source,
        }

    external: dict[int, dict] = {}
    for spool in data.get("vir_slot") or []:  # X/H/P2 系列：vir_slot[{id:"254"/"255", ...}]
        if not isinstance(spool, dict):
            continue
        sid = str(spool.get("id") or "").strip()
        if sid not in ("254", "255"):
            continue
        external[int(sid)] = _ext(int(sid), spool, "vir_slot")
    vt = data.get("vt_tray")  # A1/P1 系列：单个 vt_tray 对象（有的固件给列表）
    for item in (vt if isinstance(vt, list) else [vt] if isinstance(vt, dict) else []):
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or "").strip()
        if sid in ("254", "255"):
            slot = int(sid)
        elif not dual:
            slot = EXTERNAL_LEFT  # 单喷嘴机型只有一个外挂料盘
        else:
            continue
        prev = external.get(slot)
        if prev is not None and (prev["loaded"] or not item.get("tray_type")):
            continue  # vir_slot 已有且更新/同样为空 → 保留 vir_slot
        external[slot] = _ext(slot, item, "vt_tray")
    external_list = [external[k] for k in sorted(external)]

    dev = data.get("device") if isinstance(data.get("device"), dict) else {}
    nozzle_units = _nozzle_units_from(data, dev, dual)
    nozzles: list[float] = sorted(u["diameter"] for u in nozzle_units if isinstance(u.get("diameter"), (int, float)))

    alerts = []
    for a in (root.get("alerts") or data.get("alerts") or []):
        if isinstance(a, dict):
            alerts.append(str(a.get("message") or a.get("code") or a))
        elif a:
            alerts.append(str(a))

    online = (bool(state and state != "UNKNOWN") or bool(trays) or bool(nozzles)
              or any(e.get("loaded") for e in external_list))
    return {
        "ok": online,
        "online": online,
        "printer": printer_key,
        "engine_printer": engine_printer,
        "model": str(data.get("printer_model") or model or ""),
        "dual_extruder": dual,
        "state": state or "UNKNOWN",
        "state_text": STATE_TEXT.get(state or "UNKNOWN", state or "未知"),
        "nozzles": nozzles,
        "nozzle_units": nozzle_units,
        "nozzle_summary": nozzle_summary(nozzle_units, nozzles),
        "trays": trays,
        "external": external_list,
        "alerts": alerts,
        "fetched_at": now_text(),
    }


def loaded_spools(snapshot: dict) -> list[dict]:
    """打印机上实际装料的位置（AMS + 外挂料盘），按槽位号排序。"""
    if not isinstance(snapshot, dict):
        return []
    items = [t for t in (snapshot.get("trays") or []) + (snapshot.get("external") or [])
             if isinstance(t, dict) and t.get("loaded")]
    items.sort(key=lambda t: int(t.get("slot") or 0))
    return items


def all_spools(snapshot: dict) -> list[dict]:
    """所有已上报的槽位：AMS 槽位 + 外挂料盘。"""
    if not isinstance(snapshot, dict):
        return []
    items = [t for t in (snapshot.get("trays") or []) + (snapshot.get("external") or []) if isinstance(t, dict)]
    items.sort(key=lambda t: int(t.get("slot") or 0))
    return items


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
                "printer": printer_key, "trays": [], "external": [], "nozzles": [], "nozzle_units": [], "fetched_at": now_text()}
    printers = cfg.get("printers") or {}
    pconf = printers.get(printer_key) or {}
    eng_id = str(pconf.get("engine_id") or printer_key)
    base = {"printer": printer_key, "engine_printer": eng_id, "trays": [], "nozzles": [], "nozzle_units": [],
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
    snap = parse_status(status, printer_key=printer_key, engine_printer=eng_id,
                        model=str(pconf.get("model") or ""))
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
    return {"material": material, "color": color, "preset": preset_name,
            "filament_id": _filament_id(fil_cfg), "temp_range": _preset_temp_range(fil_cfg)}


def compare(
    snapshot: dict,
    *,
    fil_names: list[str],
    fil_cfgs: list[dict],
    machine_cfg: dict | None = None,
    ams_slot: int | None = None,
    ams_mapping: dict | None = None,
    use_external: bool = True,
) -> dict:
    """把切片要用的耗材 / 喷嘴和打印机实时状态对齐（AMS 槽位 + 外挂料盘都算候选）。

    返回：
      ok            printer 在线且全部核对通过
      skipped       没同步到（离线/无引擎/未启用）——ok=False 但不算不一致
      mismatches    [{kind, filament?, title, detail, expected?, actual?, candidates?}]
      warnings      [{kind, title, detail}]
      filament_checks  每个耗材的核对明细（含选中的槽位；slot 0–15=AMS，254/255=外挂料盘）
      ams_mapping   {"1": 槽位, ...}（1 基耗材编号 → 槽位；给 preflight / print 用，外挂为 254/255）
      use_external  false 时自动匹配只考虑 AMS（显式指定的槽位不受影响）
    """
    if not snapshot or not snapshot.get("ok"):
        return {
            "ok": False, "skipped": True,
            "reason": snapshot.get("reason") if isinstance(snapshot, dict) else "未获取到打印机状态",
            "mismatches": [], "warnings": [], "filament_checks": [],
            "ams_mapping": {}, "nozzle": None, "checked_at": now_text(),
        }

    trays = snapshot.get("trays") or []
    external = snapshot.get("external") or []
    by_slot = {int(t["slot"]): t for t in trays + external}
    reported = sorted([t for t in trays + external if t.get("loaded")], key=lambda t: int(t["slot"]))
    candidates = [t for t in reported if use_external or not t.get("external")]
    mismatches: list[dict] = []
    warnings: list[dict] = []
    checks: list[dict] = []
    mapping: dict[str, int] = {}
    dual = bool(snapshot.get("dual_extruder"))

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
                "expected_color": exp["color"], "expected_filament_id": exp.get("filament_id"),
                "slot": None, "slot_label": None, "is_external": False,
                "actual_material": None, "actual_subtype": None, "actual_color": None,
                "actual_filament_id": None, "filament_id_match": None,
                "actual_brand": None, "actual_brand_preset": None, "actual_brand_source": None,
                "actual_brand_note": "",
                "remain": None, "material_match": False, "color_match": None, "note": "",
                "printer_temp": None, "preset_temp": exp.get("temp_range")}
        chosen = None
        if i in explicit:
            slot = explicit[i]
            tray = by_slot.get(slot)
            where = "外挂料盘" if is_external(slot) else "AMS 槽位"
            if tray is None or not tray.get("loaded"):
                mismatches.append({
                    "kind": "explicit_slot_empty", "filament": i, "title": f"耗材 {i} 指定的{where}是空的",
                    "detail": f"指定的 {slot_label(slot, dual)}（slot {slot}）没有装料；打印机当前装着：{_loaded_text(reported)}",
                    "expected": name, "actual": None})
            elif not material_compatible(exp["material"], tray["material"]):
                mismatches.append({
                    "kind": "material_mismatch", "filament": i, "title": f"耗材 {i} 材料与指定的{where}不一致",
                    "detail": f"切片预设要求 {exp['material']}，但 {tray['label']} 实际装的是 {tray['material']}",
                    "expected": exp["material"], "actual": tray["material"], "slot": slot})
            else:
                chosen = tray
        else:
            cands = [t for t in candidates if material_compatible(exp["material"], t["material"])]
            if not cands:
                off_note = ""
                if not use_external and any(t.get("external") for t in reported):
                    off_note = "（配置 external_spool=off，未把外挂料盘算进自动匹配）"
                mismatches.append({
                    "kind": "filament_missing", "filament": i,
                    "title": f"打印机上没有与耗材 {i}（{exp['material'] or name}）匹配的耗材",
                    "detail": f"切片要用 {exp['material'] or '?'}（预设：{name}），但打印机当前装着：{_loaded_text(reported)}{off_note}",
                    "expected": exp["material"], "actual": _loaded_text(reported),
                    "candidates": [t["material"] for t in candidates]})
            else:
                # 多个匹配时：优先 filament_id 一致、再颜色接近（若预设带颜色）、
                # 再优先子类型名出现在预设名里、最后 AMS 优先（同分时外挂料盘槽位号 254/255 更大）
                def _rank(t):
                    fid_ok = filament_id_compatible(exp.get("filament_id"), t.get("filament_id"))
                    col = _color_close(exp["color"], t.get("color"))
                    sub = bool(t.get("subtype")) and t["subtype"].lower() in name.lower()
                    # 品牌编号一致 > 颜色接近 > 子类型名出现在预设名里 > AMS 优先（槽位号小）
                    return (0 if fid_ok is True else 1 if fid_ok is None else 2,
                            0 if col else 1, 0 if sub else 1, int(t["slot"]))

                cands.sort(key=_rank)
                chosen = cands[0]
                if len(cands) > 1:
                    item["note"] = "多个槽位同材料，已选 " + chosen["label"] + "（候选：" + "、".join(
                        f"{t['label']}" for t in cands) + "）"
        if chosen is not None:
            mapping[str(i)] = int(chosen["slot"])
            is_ext = bool(chosen.get("external"))
            where_txt = chosen.get("label") if is_ext else f"AMS {chosen['label']}"
            cc = _color_close(exp["color"], chosen.get("color"))
            if cc is False:
                warnings.append({
                    "kind": "color_diff", "filament": i,
                    "title": f"耗材 {i} 颜色与预设默认色不同（仅提示）",
                    "detail": f"{where_txt} 是 {chosen.get('color') or '未知色'}，预设默认色 {exp['color']}；"
                              f"切片文件里的耗材颜色会按实际槽位颜色用于预览，不影响材料/温度设置。"})
            remain = chosen.get("remain")
            # 外挂料盘不报余量（0/-1 已在解析时当未知）；AMS 的 0% 仍当“空了”提醒
            if isinstance(remain, int) and ((is_ext and 0 < remain <= 10) or (not is_ext and 0 <= remain <= 10)):
                warnings.append({
                    "kind": "low_filament", "filament": i,
                    "title": f"耗材 {i} 所在 {where_txt} 余量仅 {remain}%",
                    "detail": "余量偏低，起打前请确认够用（尤其多盘/大件）。"})
            # 品牌/型号核对：预设的 filament_id vs 槽位上报的 filament_id（tray_info_idx）
            fid_match = filament_id_compatible(exp.get("filament_id"), chosen.get("filament_id"))
            if fid_match is False:
                p_brand, p_model = _brand_from_name(name, fcfg)
                p_txt = (f"{p_brand} {p_model}".strip() if p_brand else name)
                c_brand = chosen.get("brand")
                c_txt = (f"{c_brand} {_mat_label(chosen['material'], chosen.get('subtype'))}".strip()
                         if c_brand else _mat_label(chosen["material"], chosen.get("subtype")))
                extra_note = ""
                if chosen.get("brand_note"):
                    extra_note = f"（{chosen['brand_note']}）"
                mismatches.append({
                    "kind": "filament_id_mismatch", "filament": i,
                    "title": f"耗材 {i} 的预设型号与打印机槽位设置不一致",
                    "detail": (f"切片预设《{name}》（{p_txt}，filament_id {exp.get('filament_id')}），但 {where_txt} 上报的是 "
                               f"{chosen.get('filament_id')}（{c_txt}）{extra_note}。"
                               f"打印机槽位上设置的不是这一款耗材（品牌/型号不同），请换用与槽位一致的预设"
                               f"（可先用 bambu_list_presets 查），或把槽位上的耗材改成与预设一致。"),
                    "expected": exp.get("filament_id"), "actual": chosen.get("filament_id"),
                    "expected_brand": p_txt, "actual_brand": c_txt,
                    "slot": int(chosen["slot"])})
            pmin, pmax = chosen.get("temp_min"), chosen.get("temp_max")
            printer_temp = [pmin, pmax] if isinstance(pmin, int) and isinstance(pmax, int) else None
            preset_temp = exp.get("temp_range")
            # 温度范围只记录用于展示（v0.5.1 起不再参与核对）
            dual_now = bool(snapshot.get("dual_extruder")) or len(snapshot.get("nozzle_units") or []) >= 2
            ex_now = slot_extruder(chosen["slot"], machine_cfg, dual_now)
            item.update({
                "slot": int(chosen["slot"]), "slot_label": chosen["label"], "is_external": is_ext,
                "actual_material": chosen["material"], "actual_subtype": chosen.get("subtype") or "",
                "actual_color": chosen.get("color"), "actual_filament_id": chosen.get("filament_id"),
                "filament_id_match": fid_match, "remain": chosen.get("remain"),
                "actual_brand": chosen.get("brand"), "actual_brand_preset": chosen.get("brand_preset"),
                "actual_brand_source": chosen.get("brand_source"),
                "actual_brand_note": chosen.get("brand_note") or "",
                "material_match": True, "color_match": cc,
                "printer_temp": printer_temp, "preset_temp": preset_temp,
                "extruder": ex_now,
                "nozzle_side": ("left" if ex_now == 1 else "right") if dual_now else "main",
            })
        checks.append(item)

    # 喷嘴（直径 + 流量类型 + 挤出机分配）
    nozzle_info = None
    units = snapshot.get("nozzle_units") or []
    dual = bool(snapshot.get("dual_extruder")) or len(units) >= 2
    expected_nozzles = []
    expected_ordered: list[float] = []
    if machine_cfg:
        raw_nd = machine_cfg.get("nozzle_diameter")
        for x in (raw_nd if isinstance(raw_nd, list) else [raw_nd]):
            f = _to_float(x)
            if f and f > 0:
                expected_ordered.append(round(f, 3))
        expected_nozzles = sorted(expected_ordered)
    reported_ordered = [float(u["diameter"]) for u in units if isinstance(u.get("diameter"), (int, float))]
    if not reported_ordered:
        reported_ordered = sorted(float(x) for x in (snapshot.get("nozzles") or []))
    reported_nozzles = sorted(reported_ordered)
    reported_flows = [normalize_flow(u.get("flow")) for u in units]
    exp_count = len(units) if units else (2 if dual else 1)
    exp_flows = _machine_flows(machine_cfg, exp_count)
    flow_info = {"reported": reported_flows, "expected": exp_flows, "match": None, "pairs": []}
    if units and any(reported_flows):
        flow_ok = True
        for idx, rf in enumerate(reported_flows):
            ef = exp_flows[idx] if idx < len(exp_flows) else None
            side = units[idx].get("side") or ("left" if idx == 0 else "right")
            flow_info["pairs"].append({"extruder": idx + 1, "side": side, "reported": rf, "expected": ef})
            if rf and ef and rf != ef:
                flow_ok = False
        flow_info["match"] = flow_ok
    if reported_nozzles and expected_nozzles:
        # 双喷嘴按挤出机顺序（左, 右）比，避免左右直径写反被排序掩盖；单喷嘴照旧
        if len(units) >= 2 and len(expected_ordered) == len(reported_ordered):
            same = all(abs(a - b) <= 0.001 for a, b in zip(reported_ordered, expected_ordered))
        else:
            same = len(reported_nozzles) == len(expected_nozzles) and all(
                abs(a - b) <= 0.001 for a, b in zip(reported_nozzles, expected_nozzles))
        nozzle_info = {"reported": reported_nozzles, "expected": expected_nozzles, "match": same,
                       "flow": flow_info, "units": units}
        if not same:
            mismatches.append({
                "kind": "nozzle_mismatch", "title": "打印机喷嘴直径与切片机型预设不一致",
                "detail": f"打印机报告喷嘴 {', '.join(f'{x:g}mm' for x in reported_nozzles)}，"
                          f"机型预设要求 {', '.join(f'{x:g}mm' for x in expected_nozzles)}",
                "expected": expected_nozzles, "actual": reported_nozzles})
    elif not reported_nozzles:
        warnings.append({"kind": "nozzle_unknown", "title": "打印机未报告喷嘴直径",
                         "detail": "已按机型预设核对耗材，喷嘴规格未核对。"})
    if flow_info["match"] is False:
        bad = [p for p in flow_info["pairs"] if p["reported"] and p["expected"] and p["reported"] != p["expected"]]
        def _side_txt(p):
            return ("左喷嘴" if p["side"] == "left" else "右喷嘴" if p["side"] == "right" else f"喷嘴 {p['extruder']}")
        rep_txt = "、".join(f"{_side_txt(p)}是{flow_label(p['reported'])}" for p in flow_info["pairs"] if p["reported"])
        exp_txt = "、".join(f"{_side_txt(p)}按{flow_label(p['expected'])}" for p in bad)
        mismatches.append({
            "kind": "nozzle_flow_mismatch",
            "title": "切片喷嘴流量类型与打印机实际喷嘴不一致（会触发 05FE_803C 暂停）",
            "detail": (f"打印机报告：{rep_txt}；但当前机型配置会按：{exp_txt} 切片。"
                       f"喷嘴流量（标准/高流量）不一致时打印机起打后会暂停并报 05FE_803C（左/右喷嘴设置与切片文件不一致）。"
                       f"请把机型预设的 nozzle_volume_type 改成与打印机一致（或用 auto_fix 自动对齐），"
                       f"并把耗材分配到装有对应耗材的那个喷嘴（filament_map：1=左、2=右）。"),
            "expected": [p["reported"] for p in flow_info["pairs"]],
            "actual": [p["expected"] for p in flow_info["pairs"]]})

    # 挤出机分配：耗材所在槽位物理上接哪个喷嘴 vs 机型配置 filament_map 分给哪个
    if dual and mapping:
        fmap = _machine_filament_map(machine_cfg, len(checks))
        for item in checks:
            slot = item.get("slot")
            if slot is None:
                continue
            ex = slot_extruder(slot, machine_cfg, dual)
            idx = int(item.get("filament") or 0) - 1
            want = fmap[idx] if 0 <= idx < len(fmap) else 1
            if ex != want:
                side_ex = "左" if ex == 1 else "右"
                side_want = "左" if want == 1 else "右"
                mismatches.append({
                    "kind": "extruder_mismatch", "filament": item.get("filament"),
                    "title": f"耗材 {item.get('filament')} 接在{side_ex}喷嘴，但切片把它分给了{side_want}喷嘴",
                    "detail": (f"耗材 {item.get('filament')} 映射到槽位 {slot}（{item.get('slot_label')}，"
                               f"物理上接{side_ex}喷嘴 / extruder {ex}），但当前机型配置的 filament_map 把它分给 "
                               f"extruder {want}（{side_want}喷嘴）。不一致时打印机不会从该槽位供料或会暂停；"
                               f"请把 filament_map 设为 {ex}（或让 auto_fix 自动对齐；"
                               f"双喷嘴外挂 254=左、255=右）。"),
                    "expected": ex, "actual": want, "slot": int(slot)})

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


def _mat_label(material, subtype) -> str:
    m = str(material or "").strip()
    sub = str(subtype or "").strip()
    if not sub:
        return m or "?"
    if m and sub.lower().startswith(m.lower()):
        return sub
    return f"{m} {sub}".strip()


def _loaded_text(loaded: list[dict]) -> str:
    if not loaded:
        return "AMS 槽位和外挂料盘都没有装料"
    return "、".join(f"{t['label']} {t['material']}" + (f"（{t['subtype']}）" if t.get("subtype") else "")
                     for t in loaded)


# --------------------------------------------------------------------------- #
# 材料不一致时：按打印机实际材料（AMS / 外挂料盘）挑一个本机有的耗材预设
# --------------------------------------------------------------------------- #

def find_preset_for_material(lib, pconf: dict, material: str, subtype_hint: str = "",
                             spools: list[dict] | dict | None = None) -> str | None:
    """在 Bambu Studio 预设里找与 material（如 PETG）匹配、且适配该打印机/喷嘴的耗材预设。

    spools 传打印机上该材料槽位的快照（可多个）：若某个预设的 filament_id 与槽位上报的
    tray_info_idx 一致会强优先（其它时候不看温度范围——v0.5.1 起温度不参与核对与选预设）。
    同时支持 @BBL 与 @Bambu Lab 两种机型后缀。
    """
    model = str(pconf.get("model") or "").strip()
    if not model or not material:
        return None
    want = norm_material(material)
    default_preset = str(pconf.get("filament_preset") or "")
    default_nozzle = re.search(r"(\d(?:\.\d)?)\s*nozzle", default_preset)
    want_nozzle = default_nozzle.group(1) if default_nozzle else None
    # @BBL X2D / @Bambu Lab X2D；要求后面是空白或结尾，避免 @BBL A1M 被当成 A1
    model_tag = re.compile(r"@\s*(?:bbl|bambu\s+lab)\s+" + re.escape(model) + r"(?=\s|$)", re.I)

    if isinstance(spools, dict):
        spools = [spools]
    spool_list = [t for t in (spools or []) if isinstance(t, dict)]
    hint = (subtype_hint or "").strip().lower()
    if not hint:
        hint = next((str(t.get("subtype") or "").strip().lower()
                     for t in spool_list if t.get("subtype")), "")
    spool_fids = {str(t.get("filament_id") or "").strip().upper() for t in spool_list if t.get("filament_id")}

    scored: list[tuple[int, int, str]] = []
    for name in lib.list("filament"):
        low = name.lower()
        is_user = hasattr(lib, "origin") and lib.origin("filament", name) == "user"
        model_miss = not bool(model_tag.search(name))
        if model_miss and not is_user:
            continue        # 系统预设必须写清机型；用户自建预设名里可能没写机型，允许但降权
        m = re.search(r"(\d(?:\.\d)?)\s*nozzle", name)
        nozzle = m.group(1) if m else None
        if want_nozzle and nozzle is not None and nozzle != want_nozzle:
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
        if model_miss:
            score -= 2
        if is_user:
            score += 10     # 用户自建预设优先：通常是用户为该机型/耗材调好的参数
        elif name.startswith("Bambu "):
            score += 4
        elif not low.startswith("generic"):
            score += 3      # 第三方预设
        if hint and hint in low:
            score += 3
        elif not hint and want.lower() in low:
            score += 1
            if "basic" in low:
                score += 1
        # filament_id 与槽位一致（例如都是 GFG02=Bambu PETG HF）→ 强优先；已知不一致 → 降权
        fid = _filament_id(cfg)
        if fid and spool_fids:
            if fid in spool_fids:
                score += 10
            elif _STD_FILAMENT_ID.match(fid) and any(_STD_FILAMENT_ID.match(x) for x in spool_fids):
                score -= 4
        scored.append((-score, len(name), name))
    if not scored:
        return None
    scored.sort()
    return scored[0][2]


def _brand_from_name(name: str, cfg: dict | None = None) -> tuple[str | None, str]:
    """从预设名 / 预设配置里取品牌与型号名。

    "大简 PETG HF @Bambu Lab X2D 0.4 nozzle" → ("大简", "PETG HF")；
    "Bambu PETG HF @BBL X2D 0.4 nozzle" → ("Bambu", "PETG HF")；
    "Generic PETG @BBL X2D 0.4 nozzle" → ("Generic", "PETG")。
    """
    base = str(name or "").split(" @")[0].strip()
    if not base:
        return None, ""
    brand = None
    vendor = _first((cfg or {}).get("filament_vendor")) if isinstance(cfg, dict) else None
    if isinstance(vendor, str) and vendor.strip():
        brand = vendor.strip()
    if not brand:
        toks = base.split()
        brand = toks[0] if toks else None
    if brand and base.lower().startswith(brand.lower() + " "):
        model = base[len(brand):].strip()
    else:
        model = base
    return brand, model or base


def resolve_filament_brand(lib, filament_id, *, model: str = "", material: str = "",
                           subtype: str = "") -> dict:
    """按槽位上报的 filament_id（tray_info_idx）反查本机预设 → 品牌名 / 预设名 / 来源。

    返回 {"ok", "filament_id", "brand", "model", "preset", "source", "matches", "reason"}；
    查不到时 ok=False，并在 reason 里写明原因（第三方/自定义耗材，本机没有对应预设）。
    """
    fid = str(filament_id or "").strip().upper()
    out: dict = {"ok": False, "filament_id": fid or None, "brand": None, "model": "",
                 "preset": None, "source": None, "matches": [], "reason": ""}
    if not fid:
        out["reason"] = "槽位没有上报耗材型号 ID（tray_info_idx / filament_id），无法判断品牌"
        return out
    if lib is None:
        out["reason"] = "预设库不可用，无法反查品牌"
        return out
    found: list[tuple[int, int, str, dict]] = []
    tag = re.compile(r"@\s*(?:bbl|bambu\s+lab)\s+" + re.escape(str(model or "").strip()) + r"(?=\s|$)", re.I) \
        if str(model or "").strip() else None
    for name in lib.list("filament"):
        try:
            cfg = lib.resolve("filament", name)
        except Exception:  # noqa: BLE001
            continue
        if _filament_id(cfg) != fid:
            continue
        score = 0
        low = name.lower()
        if tag is not None and tag.search(name):
            score += 4
        if material and material_compatible(_first(cfg.get("filament_type")), material):
            score += 2
        if subtype and subtype.lower() in low:
            score += 2
        if hasattr(lib, "origin") and lib.origin("filament", name) == "user":
            score += 1
        found.append((-score, len(name), name, cfg))
    if not found:
        out["reason"] = (f"本机预设库里没有 filament_id={fid} 的耗材预设（可能是第三方/自定义耗材，Studio 里没有对应预设；"
                         f"可在 Studio 新建该耗材预设，或在打印机上改选已有预设）")
        return out
    found.sort()
    _, _, name, cfg = found[0]
    brand, model_name = _brand_from_name(name, cfg)
    out.update({
        "ok": True, "brand": brand, "model": model_name, "preset": name,
        "source": lib.origin("filament", name) if hasattr(lib, "origin") else None,
        "matches": [m[2] for m in found[:6]],
    })
    return out


def attach_brands(snapshot: dict, lib, model: str = "") -> dict:
    """给快照里每个已装料槽位（AMS + 外挂）补上品牌反查结果：

    brand        品牌名（如 "大简"）
    brand_preset 反查到的预设全名（如 "大简 PETG HF @Bambu Lab X2D 0.4 nozzle"）
    brand_source "user" / "system"
    brand_note   查不到时的原因说明（查到时为空串）
    brand_ok     True/False
    """
    if not isinstance(snapshot, dict) or lib is None:
        return snapshot
    for t in (snapshot.get("trays") or []) + (snapshot.get("external") or []):
        if not isinstance(t, dict) or not t.get("loaded"):
            continue
        r = resolve_filament_brand(lib, t.get("filament_id"), model=model,
                                   material=t.get("material") or "", subtype=t.get("subtype") or "")
        t["brand"] = r.get("brand")
        t["brand_preset"] = r.get("preset")
        t["brand_source"] = r.get("source")
        t["brand_note"] = r.get("reason") if not r.get("ok") else ""
        t["brand_ok"] = bool(r.get("ok"))
    return snapshot


def summarize_for_job(snapshot: dict, comparison: dict) -> dict:
    """落盘到 job.json 的同步记录（剪掉用不到的大字段）。"""
    snap = snapshot or {}
    out = {
        "fetched_at": snap.get("fetched_at") or now_text(),
        "online": bool(snap.get("online")),
        "state": snap.get("state"),
        "state_text": snap.get("state_text"),
        "nozzles": snap.get("nozzles") or [],
        "nozzle_units": snap.get("nozzle_units") or [],
        "nozzle_summary": snap.get("nozzle_summary") or nozzle_summary(snap.get("nozzle_units"), snap.get("nozzles")),
        "trays": [{"slot": t["slot"], "label": t["label"], "material": t["material"],
                   "subtype": t.get("subtype") or "", "filament_id": t.get("filament_id"),
                   "color": t.get("color"),
                   "brand": t.get("brand"), "brand_preset": t.get("brand_preset"),
                   "brand_source": t.get("brand_source"), "brand_note": t.get("brand_note") or "",
                   "brand_ok": t.get("brand_ok"),
                   "remain": t.get("remain"), "temp_min": t.get("temp_min"), "temp_max": t.get("temp_max"),
                   "loaded": bool(t.get("loaded"))}
                  for t in (snap.get("trays") or [])],
        "external": [{"slot": e["slot"], "label": e["label"], "material": e.get("material") or "",
                      "subtype": e.get("subtype") or "", "filament_id": e.get("filament_id"),
                      "color": e.get("color"), "remain": e.get("remain"),
                      "brand": e.get("brand"), "brand_preset": e.get("brand_preset"),
                      "brand_source": e.get("brand_source"), "brand_note": e.get("brand_note") or "",
                      "brand_ok": e.get("brand_ok"),
                      "temp_min": e.get("temp_min"), "temp_max": e.get("temp_max"),
                      "loaded": bool(e.get("loaded")), "external": True, "source": e.get("source") or ""}
                     for e in (snap.get("external") or [])],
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
