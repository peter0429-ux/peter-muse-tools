"""把一次切片的检查结果渲染成自包含的 HTML 卡片（单文件、内嵌预览图、无外部资源）。

卡片内容：预览图、预计时间/耗材/层高、耗材与 AMS 匹配表、打印机同步结果、
自动修正记录、警告与错误、检查明细、自动查过的拓竹 Wiki 参考。
设计：干净的扁平 2D 极简，初音配色（青 #39C5BB + 粉 #F49AC1），浅色底。
"""
from __future__ import annotations

import base64
import html
import time
from pathlib import Path

from . import __version__
from .slicer import format_duration
from .sync import flow_label

STATUS_META = {
    "ok": ("检查通过", "ok"),
    "warning": ("有警告", "warn"),
    "error": ("需要处理", "err"),
}
_SEVERITY_LABEL = {"error": "错误", "warning": "警告"}


def esc(v) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _fmt_g(v) -> str:
    try:
        return f"{float(v):.2f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return "—"


def _safe_color(c) -> str:
    s = str(c or "").strip()
    if len(s) == 7 and s.startswith("#") and all(ch in "0123456789abcdefABCDEF" for ch in s[1:]):
        return s
    return "#9AA6B2"


def _wiki_href(url: str) -> str:
    u = str(url or "").strip()
    return u if u.startswith("https://wiki.bambulab.com/") else "#"


def _img_data_uri(path: Path) -> str | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def _status_mark(ok: bool | None, skipped: bool = False) -> str:
    if skipped:
        return '<span class="mk skip" title="跳过">–</span>'
    return '<span class="mk yes" title="通过">✓</span>' if ok else '<span class="mk no" title="未通过">✕</span>'


def _mat_label(material, subtype) -> str:
    """PETG + "PETG HF" → "PETG HF"，避免材料名和子类型重复。"""
    m = str(material or "").strip()
    sub = str(subtype or "").strip()
    if not sub:
        return m or "?"
    if m and sub.lower().startswith(m.lower()):
        return sub
    return f"{m} {sub}".strip()


def _temp_label(t: dict) -> str:
    """打印机上该槽位设置的喷嘴温度范围 → "220–270℃"；没有则空串。"""
    lo, hi = (t or {}).get("temp_min"), (t or {}).get("temp_max")
    if isinstance(lo, int) and isinstance(hi, int):
        return f"{lo}–{hi}℃"
    return ""


def _with_brand(material, subtype, brand) -> str:
    """材料/子类型标签前加品牌名：("PETG", "PETG HF", "大简") → "大简 PETG HF"。"""
    mat = _mat_label(material, subtype)
    b = str(brand or "").strip()
    if b and b.lower() not in mat.lower():
        return f"{b} {mat}".strip()
    return mat


def _chips(trays: list[dict]) -> str:
    loaded = sorted([t for t in trays if t.get("loaded")], key=lambda t: int(t.get("slot") or 0))
    if not loaded:
        return '<span class="muted">AMS 槽位和外挂料盘都没有装料</span>'
    out = []
    for t in loaded:
        remain = t.get("remain")
        rem = f"{remain}%" if isinstance(remain, int) and remain >= 0 else "余量未知"
        color = _safe_color(t.get("color"))
        label = f"{t.get('label', '?')} · {_with_brand(t.get('material'), t.get('subtype'), t.get('brand'))}"
        tt = _temp_label(t)
        if tt:
            label += f" · {tt}"
        cls = "chip ext" if t.get("external") else "chip"
        out.append(
            f'<span class="{cls}"><i class="dot" style="background:{color}"></i>'
            f'<b>{esc(label)}</b><em>{esc(rem)}</em></span>')
    return "".join(out)


def _filament_rows(job: dict, sync: dict) -> str:
    settings = job.get("settings") or {}
    stats = (job.get("stats") or {}).get("filaments") or []
    presets = settings.get("filament_presets") or []
    checks = {int(c.get("filament", i + 1)): c for i, c in enumerate((sync or {}).get("filament_checks") or [])}
    rows = []
    n = max(len(presets), len(stats), len(checks))
    for i in range(1, n + 1):
        st = next((s for s in stats if int(s.get("slot", i)) == i), stats[i - 1] if i - 1 < len(stats) else {})
        preset = presets[i - 1] if i - 1 < len(presets) else "—"
        ck = checks.get(i)
        exp_color = (ck or {}).get("expected_color") or st.get("color")
        material = (ck or {}).get("expected_material") or st.get("type") or "—"
        used = st.get("used_g")
        used_s = f"{_fmt_g(used)} g" if used is not None else "—"
        if ck and ck.get("slot_label"):
            ams = (f"<b>{esc(ck['slot_label'])}</b> · "
                   f"{esc(_with_brand(ck.get('actual_material'), ck.get('actual_subtype'), ck.get('actual_brand')))}")
            if ck.get("slot") is not None and int(ck["slot"]) >= 254:
                ams += ' <span class="tag ext-tag">外挂</span>'
            if ck.get("actual_color"):
                ams += f' <i class="dot" style="background:{_safe_color(ck["actual_color"])}"></i>'
            remain = ck.get("remain")
            ams += f' <span class="muted">（余量 {remain}%）</span>' if isinstance(remain, int) and remain >= 0 else ""
            ptemp = ck.get("printer_temp")
            if isinstance(ptemp, list) and len(ptemp) == 2:
                ams += f'<div class="sub2">打印机参数：{ptemp[0]}–{ptemp[1]}℃</div>'
            if ck.get("actual_brand_note"):
                ams += f'<div class="sub2">品牌未识别：{esc(ck["actual_brand_note"])}</div>'
            mark = _status_mark(bool(ck.get("material_match")))
            if ck.get("color_match") is False:
                mark += ' <span class="tag warn-tag">颜色不同</span>'
            if ck.get("filament_id_match") is False:
                mark += ' <span class="tag warn-tag">型号不同</span>'
        elif sync and not sync.get("skipped") and sync.get("trays") is not None:
            ams = '<span class="muted">未匹配</span>'
            mark = _status_mark(False)
        else:
            ams = '<span class="muted">未同步</span>'
            mark = _status_mark(None, skipped=True)
        rows.append(
            "<tr>"
            f'<td class="num">{i}</td>'
            f'<td class="pname"><i class="dot" style="background:{_safe_color(exp_color)}"></i>{esc(preset)}</td>'
            f"<td>{esc(material)}</td>"
            f'<td class="num">{esc(used_s)}</td>'
            f"<td>{ams}</td>"
            f'<td class="ctr">{mark}</td>'
            "</tr>")
    return "\n".join(rows) or '<tr><td colspan="6" class="muted">没有耗材记录</td></tr>'


def _changes_html(changes: list[dict]) -> str:
    if not changes:
        return '<p class="empty">本次没有自动修正的地方。</p>'
    out = ['<ol class="changes">']
    for c in changes:
        frm, to = c.get("from"), c.get("to")
        arrow = ""
        if frm is not None or to is not None:
            arrow = f'<div class="swap"><span class="from">{esc(frm)}</span><span class="arr">→</span><span class="to">{esc(to)}</span></div>'
        out.append(
            f'<li><div class="ct"><span class="badge auto">自动修正</span>{esc(c.get("title"))}</div>'
            f'{arrow}<div class="why">{esc(c.get("why"))}</div></li>')
    out.append("</ol>")
    return "".join(out)


def _findings_html(review: dict) -> str:
    errs = review.get("errors") or []
    warns = review.get("warnings") or []
    if not errs and not warns:
        return '<p class="empty ok-empty">没有发现错误或警告。</p>'
    out = ['<ul class="findings">']
    for f in errs + warns:
        sev = "error" if f in errs else "warning"
        auto = ' <span class="tag auto-tag">已尝试修正</span>' if f.get("auto_fix") else ""
        out.append(
            f'<li class="f {sev}"><div class="ft"><span class="badge {sev}">{_SEVERITY_LABEL[sev]}</span>'
            f'{esc(f.get("title"))}{auto}</div><div class="fd">{esc(f.get("detail"))}</div></li>')
    out.append("</ul>")
    return "".join(out)


def _checks_body(review: dict) -> str:
    checks = review.get("checks") or []
    if not checks:
        return '<p class="muted">没有检查明细</p>'
    items = []
    for c in checks:
        items.append(
            f'<li>{_status_mark(c.get("ok"), bool(c.get("skipped")))}'
            f'<span class="cl">{esc(c.get("label"))}</span>'
            f'<span class="cd">{esc(c.get("detail"))}</span></li>')
    return '<ul class="checklist">' + "".join(items) + "</ul>"


def _fold(title: str, meta: str, body: str) -> str:
    """默认折叠的明细块（原生 <details>，无需 JS）。"""
    meta_html = f'<span class="ft-meta">{esc(meta)}</span>' if meta else '<span class="ft-meta"></span>'
    return (f'<details class="fold"><summary><span class="ft-title">{esc(title)}</span>{meta_html}'
            f'<i class="chev"></i></summary><div class="fbody">{body}</div></details>')


def _nozzle_summary(sync: dict) -> str:
    """喷嘴速览：有每喷嘴单位时带左右与流量类型，例如「左 0.4mm 高流量 · 右 0.4mm 标准」。"""
    units = (sync or {}).get("nozzle_units") or []
    parts = []
    for u in units:
        if not isinstance(u, dict):
            continue
        d = u.get("diameter")
        dtxt = f"{float(d):g}mm" if isinstance(d, (int, float)) and d else "?"
        side = u.get("side")
        side_txt = {"left": "左主 ", "right": "右辅 ", "main": ""}.get(side, "")
        flow = u.get("flow")
        ftxt = f" {flow_label(flow)}" if flow else ""
        parts.append(f"{side_txt}{dtxt}{ftxt}")
    if parts:
        return " · ".join(parts)
    nozzles = (sync or {}).get("nozzles") or []
    return " + ".join(f"{n:g}" for n in nozzles) + " mm" if nozzles else ""


def _quick_html(sync: dict) -> str:
    """卡片首屏的同步速览：只放这次真正用到的槽位，其余细节折叠。"""
    if not sync or sync.get("skipped") or not sync.get("checked_at"):
        return ('<div class="quick bad"><div class="qrow"><span class="qdot"></span><b>打印机同步</b>'
                '<span class="qm">未同步到打印机状态（切片仍有效，起打前请自行确认）</span></div></div>')
    nozzle_txt = _nozzle_summary(sync) or "喷嘴未报告"
    state = sync.get("state_text") or sync.get("state") or "未知"
    chips = []
    for ck in sync.get("filament_checks") or []:
        if not ck.get("slot_label"):
            continue
        ext = ck.get("slot") is not None and int(ck["slot"]) >= 254
        cls = "chip ext" if ext else "chip"
        label = (f"耗材 {ck.get('filament')} → {ck.get('slot_label')} · "
                 f"{_with_brand(ck.get('actual_material'), ck.get('actual_subtype'), ck.get('actual_brand'))}")
        ptemp = ck.get("printer_temp")
        if isinstance(ptemp, list) and len(ptemp) == 2:
            label += f" · {ptemp[0]}–{ptemp[1]}℃"
        if ext:
            label += " · 外挂"
        color = _safe_color(ck.get("actual_color"))
        remain = ck.get("remain")
        rem = f"{remain}%" if isinstance(remain, int) and remain >= 0 else "余量未知"
        chips.append(f'<span class="{cls}"><i class="dot" style="background:{color}"></i>'
                     f'<b>{esc(label)}</b><em>{esc(rem)}</em></span>')
    chips_html = "".join(chips) if chips else '<span class="muted">没有匹配到耗材槽位</span>'
    return ('<div class="quick"><div class="qrow"><span class="qdot"></span><b>打印机同步</b>'
            f'<span class="qm">{esc(state)} · {esc(nozzle_txt)}</span></div>'
            f'<div class="chips">{chips_html}</div></div>')


def _sync_html(sync: dict) -> str:
    if not sync or sync.get("skipped") or not sync.get("checked_at"):
        reason = (sync or {}).get("reason") or "未启用或没有取到打印机状态"
        return (f'<div class="note warn-note"><b>未同步打印机状态</b>'
                f'<span>{esc(reason)}。本次切片没有和打印机上的 AMS / 外挂料盘 / 喷嘴核对，起打前请自行确认。</span></div>')
    nozzle_txt = _nozzle_summary(sync) or "未报告"
    state = sync.get("state_text") or sync.get("state") or "未知"
    mism = sync.get("mismatches") or []
    nozzle_info = sync.get("nozzle") or {}
    nozzle_bad = bool(nozzle_info) and nozzle_info.get("match") is False
    summary = (
        '<div class="sync-line">'
        f'<span><em>状态</em>{esc(state)}</span>'
        f'<span><em>喷嘴</em>{esc(nozzle_txt)}</span>'
        f'<span><em>核对时间</em>{esc(sync.get("fetched_at") or sync.get("checked_at") or "—")}</span>'
        f'<span><em>AMS / 外挂料盘</em></span>'
        "</div>"
        f'<div class="chips">{_chips((sync.get("trays") or []) + (sync.get("external") or []))}</div>'
    )
    if mism or nozzle_bad:
        rows = "".join(f'<li><b>{esc(m.get("title"))}</b>：{esc(m.get("detail"))}</li>' for m in mism)
        return summary + f'<ul class="mism">{rows}</ul>'
    return summary


def _wiki_html(wiki: dict) -> str:
    if not wiki or not wiki.get("ok"):
        reason = (wiki or {}).get("reason") or "未查询"
        return (f'<div class="note"><b>本次没有查到 Wiki 参考</b><span>{esc(reason)}（不影响切片与起打）</span></div>')
    pages = wiki.get("pages") or []
    tips = wiki.get("tips") or []
    out = ['<ul class="wiki">']
    for p in pages:
        href = _wiki_href(p.get("url"))
        out.append(
            f'<li><a href="{esc(href)}" target="_blank" rel="noopener">{esc(p.get("title"))}</a>'
            f'<div class="ws">{esc(p.get("snippet"))}</div></li>')
    out.append("</ul>")
    if tips:
        out.append('<div class="tips"><em>要点摘录</em><ul>' + "".join(f"<li>{esc(t)}</li>" for t in tips) + "</ul></div>")
    q = wiki.get("queries") or []
    out.append(f'<div class="wiki-foot">查询：{esc("、".join(q) if q else "固定栏目页")} · 查于 {esc(wiki.get("checked_at") or "—")}</div>')
    return "".join(out)


CSS = """
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{background:#EEF3F4;color:#12212B;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;line-height:1.55;-webkit-font-smoothing:antialiased}
.card{max-width:780px;margin:28px auto;background:#fff;border-radius:20px;overflow:hidden;box-shadow:0 1px 2px rgba(18,33,43,.05),0 18px 40px -18px rgba(18,33,43,.22)}
.bar{height:7px;background:linear-gradient(90deg,#39C5BB 0 74%,#F49AC1 74% 100%)}
.pad{padding:24px 28px 8px}
.top{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.brand{font-size:12px;letter-spacing:.14em;text-transform:uppercase;color:#5B6E7B;font-weight:700}
.brand i{display:inline-block;width:9px;height:9px;border-radius:50%;background:#39C5BB;margin-right:7px;vertical-align:0}
.pill{display:inline-flex;align-items:center;gap:6px;padding:4px 12px;border-radius:999px;font-size:12.5px;font-weight:700}
.pill.ok{background:#E4F7F5;color:#0E857D}
.pill.warn{background:#FDF3DC;color:#96660A}
.pill.err{background:#FCE6E6;color:#B43A3A}
h1{font-size:25px;line-height:1.25;margin:14px 0 4px;word-break:break-word}
.sub{color:#5B6E7B;font-size:13.5px;margin:0 0 18px}
.sub b{color:#12212B;font-weight:600}
.hero{display:grid;grid-template-columns:230px 1fr;gap:18px;align-items:stretch}
.pv{background:#0F1B22;border-radius:14px;display:flex;align-items:center;justify-content:center;min-height:230px;overflow:hidden}
.pv img{width:100%;height:auto;display:block}
.pv .none{color:#7E8F9C;font-size:13px;padding:20px;text-align:center}
.metrics{display:grid;grid-template-columns:1fr 1fr;gap:10px;align-content:stretch}
.m{border:1px solid #E3EAEE;border-radius:12px;padding:12px 14px;background:#FAFCFC;min-height:74px}
.m em{display:block;font-style:normal;font-size:11.5px;letter-spacing:.06em;color:#6A7C88;margin-bottom:2px}
.m b{font-size:22px;line-height:1.2;font-weight:700;font-variant-numeric:tabular-nums}
.m b small{font-size:12px;font-weight:600;color:#5B6E7B;margin-left:3px}
.m.accent b{color:#0E9E95}
.m.pink b{color:#D9669C}
.sec{padding:22px 28px 0}
.sec h2{font-size:13px;letter-spacing:.08em;text-transform:uppercase;color:#3C5160;margin:0 0 10px;display:flex;align-items:center;gap:8px}
.sec h2:before{content:"";width:7px;height:7px;border-radius:2px;background:#39C5BB;display:inline-block}
.sec h2 .cnt{font-weight:600;color:#7A8C99;letter-spacing:0;text-transform:none}
table{width:100%;border-collapse:collapse;font-size:13.5px}
th{text-align:left;font-size:11.5px;letter-spacing:.05em;color:#6A7C88;font-weight:600;padding:0 8px 7px;border-bottom:1px solid #E3EAEE}
td{padding:9px 8px;border-bottom:1px solid #EEF2F4;vertical-align:middle}
td.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
td.ctr{text-align:center;width:92px}
th:first-child,td:first-child{padding-left:2px}
th:last-child,td:last-child{padding-right:2px}
.dot{display:inline-block;width:11px;height:11px;border-radius:50%;margin-right:7px;vertical-align:-1px;border:1px solid rgba(18,33,43,.12)}
.mk{display:inline-block;width:20px;height:20px;line-height:20px;border-radius:50%;font-size:12px;font-weight:700;text-align:center}
.mk.yes{background:#E4F7F5;color:#0E857D}.mk.no{background:#FCE6E6;color:#B43A3A}.mk.skip{background:#EEF2F4;color:#7A8C99}
.tag{display:inline-block;font-size:11px;padding:1px 7px;border-radius:6px;font-weight:700;margin-left:5px;vertical-align:1px}
.warn-tag{background:#FDF3DC;color:#96660A}.auto-tag{background:#E4F7F5;color:#0E857D}.ext-tag{background:#FCE9F2;color:#B0467C}
.sync-line{display:flex;flex-wrap:wrap;gap:6px 20px;font-size:13.5px;margin-bottom:9px}
.sync-line em{font-style:normal;color:#6A7C88;font-size:12px;margin-right:6px}
.chips{display:flex;flex-wrap:wrap;gap:7px;min-width:0;max-width:100%}
.chip{display:inline-flex;align-items:center;flex-wrap:wrap;row-gap:2px;gap:2px;border:1px solid #E3EAEE;border-radius:9px;padding:4px 9px;font-size:12.5px;background:#FAFCFC;max-width:100%;min-width:0}
.chip b{font-weight:600;margin-left:4px;overflow-wrap:anywhere}
.chip em{font-style:normal;color:#6A7C88;margin-left:6px;font-size:11.5px}
.chip.ext{border-color:#F3C6DB;background:#FFF8FB}
.note{border:1px dashed #D8E2E7;border-radius:12px;padding:11px 13px;font-size:13px;background:#FAFCFC}
.note b{display:block;margin-bottom:2px}
.note span{color:#5B6E7B}
.warn-note{border-color:#F0D9A6;background:#FFFAEE}
.warn-note b{color:#96660A}
ul.findings,ul.changes,ul.wiki,ul.mism{list-style:none;margin:0;padding:0}
ul.findings li.f,ul.changes li{border-radius:12px;padding:11px 13px;margin-bottom:8px;font-size:13.5px}
li.f.error{background:#FDF1F1;border-left:4px solid #E05252}
li.f.warning{background:#FFF8E8;border-left:4px solid #E8A317}
.ft{font-weight:650;margin-bottom:3px}
.fd,.why,.ws{color:#435866;font-size:13px;word-break:break-word;overflow-wrap:anywhere}
.badge{display:inline-block;font-size:11px;font-weight:700;padding:1px 7px;border-radius:6px;margin-right:7px;vertical-align:1px}
.badge.error{background:#F7C9C9;color:#8F2626}.badge.warning{background:#F6DFA6;color:#7A5207}
.badge.auto{background:#CFEFEC;color:#0B6E67}
.changes li{border:1px solid #E3EAEE;background:#FAFCFC}
.ct{font-weight:650}
.swap{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:6px 0 4px;font-size:12.5px}
.swap .from{background:#F0F3F5;border-radius:6px;padding:2px 8px;text-decoration:line-through;color:#6A7C88;word-break:break-all}
.swap .to{background:#E4F7F5;border-radius:6px;padding:2px 8px;color:#0B6E67;font-weight:600;word-break:break-all}
.swap .arr{color:#8A9BA7;font-weight:700}
.empty{margin:0;color:#5B6E7B;font-size:13.5px}
.ok-empty{color:#0E857D}
.wiki li{padding:9px 0;border-bottom:1px solid #EEF2F4}
.wiki li:last-child{border-bottom:none}
.wiki a{color:#0B8F87;font-weight:650;text-decoration:none;font-size:14px}
.wiki a:hover{text-decoration:underline}
.ws{margin-top:3px}
.tips{margin-top:10px;background:#F3FBFB;border-radius:12px;padding:10px 14px;font-size:13px}
.tips em{font-style:normal;font-size:11.5px;letter-spacing:.06em;color:#0B8F87;font-weight:700;display:block;margin-bottom:3px}
.tips ul{margin:0;padding-left:18px}
.tips li{margin:2px 0}
.wiki-foot{font-size:11.5px;color:#7A8C99;margin-top:8px}
.quick{margin-top:14px;border:1px solid #E3EAEE;border-radius:12px;padding:10px 13px;background:#FAFCFC}
.quick.bad{border-color:#F0D9A6;background:#FFFAEE}
.qrow{display:flex;align-items:center;gap:8px;font-size:13px;flex-wrap:wrap}
.qrow b{font-weight:650}
.qdot{width:8px;height:8px;border-radius:50%;background:#39C5BB;display:inline-block;flex:none}
.quick.bad .qdot{background:#E8A317}
.qm{color:#5B6E7B}
.quick .chips{margin-top:7px}
.sec.folds{padding-top:20px;padding-bottom:10px}
.fold{border:1px solid #E3EAEE;border-radius:12px;background:#FAFCFC;padding:0 14px;margin-bottom:8px;max-width:100%;overflow:hidden}
.fold:last-child{margin-bottom:0}
.fold summary{list-style:none;display:flex;align-items:center;gap:8px;cursor:pointer;padding:12px 0;font-size:13px;color:#3C5160;font-weight:650;user-select:none}
.fold summary::-webkit-details-marker{display:none}
.fold summary::marker{content:""}
.ft-title{display:inline-flex;align-items:center;flex:none}
.ft-title:before{content:"";display:inline-block;width:7px;height:7px;border-radius:2px;background:#39C5BB;margin-right:8px}
.ft-meta{font-weight:500;color:#7A8C99;font-size:12px;margin-left:auto;padding-right:4px;text-align:right;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.chev{width:8px;height:8px;border-right:1.8px solid #7A8C99;border-bottom:1.8px solid #7A8C99;transform:rotate(45deg);transition:transform .18s;margin:0 2px 3px 4px;flex:none}
.fold[open] .chev{transform:rotate(-135deg);margin-bottom:-2px}
.fold[open] summary{padding-bottom:10px}
.fbody{border-top:1px solid #E9EFF2;padding:12px 0 14px;min-width:0}
.table-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch;max-width:100%}
.table-wrap table{min-width:620px}
td.pname{min-width:168px;word-break:break-word}
.sub2{color:#7A8C99;font-size:11.5px;margin-top:2px}
.pv{position:relative}
.pv-tag{position:absolute;left:10px;bottom:9px;background:rgba(9,16,21,.72);color:#B9C8D2;font-size:10.5px;line-height:1.4;padding:2px 8px;border-radius:999px}
ul.checklist{list-style:none;margin:0;padding:0}
ul.checklist li{display:flex;gap:8px;align-items:flex-start;font-size:12.5px;padding:5px 0;border-bottom:1px dashed #E4EBEF}
ul.checklist li:last-child{border-bottom:none}
ul.checklist .cl{font-weight:600;min-width:92px;color:#3C5160;flex:none}
ul.checklist .cd{color:#5B6E7B;word-break:break-word}
.muted{color:#7A8C99}
.foot{margin-top:20px;padding:14px 28px 22px;border-top:1px solid #EEF2F4;color:#7A8C99;font-size:11.5px;display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap}
.foot b{color:#5B6E7B;font-weight:600}
@media (max-width:640px){
  .card{margin:0;border-radius:0}
  .pad,.sec{padding-left:18px;padding-right:18px}
  .foot{padding-left:18px;padding-right:18px}
  .hero{grid-template-columns:1fr}
  .pv{min-height:200px}
  .pv img{max-height:260px;width:auto;margin:0 auto}
  .m b{font-size:19px}
  .ft-meta{max-width:46%}
  .fold{padding:0 12px}
  ul.checklist .cl{min-width:76px}
}
"""


def build_card(cfg: dict, job: dict, job_dir: str | Path | None = None, *,
               process_cfg: dict | None = None, machine_cfg: dict | None = None) -> dict:
    """生成 <job_dir>/card.html 并返回卡片元信息。"""
    report = job.get("report") or {}
    if job_dir is None:
        from . import config as C
        job_dir = C.jobs_dir(cfg) / str(job.get("job_id") or "")
    jdir = Path(job_dir)
    out = jdir / "card.html"

    status = report.get("status") or "warning"
    label, cls = STATUS_META.get(status, STATUS_META["warning"])
    settings = job.get("settings") or {}
    stats = job.get("stats") or {}
    sync = report.get("sync") or {}
    review = report.get("review") or {}
    wiki = report.get("wiki") or {}
    changes = report.get("changes") or []
    printer = report.get("printer") or {}
    model_name = (job.get("input") or {}).get("name") or "未命名模型"
    process_name = settings.get("process_preset") or "—"
    plate = settings.get("plate", 1)
    plate_text = "全部盘合计" if plate == 0 else f"第 {plate} 盘"
    layer_h = None
    support = None
    nozzle = None
    if process_cfg:
        layer_h = process_cfg.get("layer_height")
        support = process_cfg.get("enable_support")
    if machine_cfg:
        nd = machine_cfg.get("nozzle_diameter")
        nozzle = " + ".join(f"{float(x):g}" for x in (nd if isinstance(nd, list) else [nd]) if str(x).replace(".", "", 1).isdigit()) or None

    preview_path = jdir / "preview.png"
    preview_source = (report.get("preview") or {}).get("source") or ""
    data_uri = _img_data_uri(preview_path)
    if data_uri:
        tag = ""
        if preview_source == "render":
            tag = '<span class="pv-tag">软件渲染预览</span>'
        elif preview_source == "model_3mf":
            tag = '<span class="pv-tag">来自 3MF 缩略图</span>'
        elif plate == 0 and (report.get("preview") or {}).get("plate"):
            tag = f'<span class="pv-tag">第 {esc(report["preview"]["plate"])} 盘预览</span>'
        preview_html = f'<img src="{data_uri}" alt="切片预览图">{tag}'
    else:
        preview_html = '<div class="none">这次切片没有取到预览图</div>'

    time_s = stats.get("predicted_time_s")
    time_txt = format_duration(time_s) if time_s else "未知"
    weight = stats.get("weight_g")
    metrics = [
        ("预计时间", f"{esc(time_txt)}", "accent"),
        ("耗材用量", f"{esc(_fmt_g(weight))}<small>g</small>" if weight is not None else "—", ""),
        ("层高", f"{esc(f'{float(layer_h):g}')}<small>mm</small>" if layer_h not in (None, "") and str(layer_h).replace(".", "", 1).isdigit() else "—", "pink"),
        ("喷嘴", f"{esc(nozzle)}<small>mm</small>" if nozzle else "—", ""),
    ]
    metrics_html = "".join(
        f'<div class="m {c}"><em>{esc(t)}</em><b>{v}</b></div>' for t, v, c in metrics)

    cards = []
    for f in (review.get("errors") or []) + (review.get("warnings") or []):
        sev = "error" if f in (review.get("errors") or []) else "warning"
        cards.append(
            f'<li class="f {sev}"><div class="ft"><span class="badge {sev}">{_SEVERITY_LABEL[sev]}</span>'
            f'{esc(f.get("title"))}</div><div class="fd">{esc(f.get("detail"))}</div></li>')
    findings_html = ('<ul class="findings">' + "".join(cards) + "</ul>") if cards else (
        '<p class="empty ok-empty">没有发现错误或警告。</p>')

    gen = report.get("generated_at") or time.strftime("%Y-%m-%d %H:%M:%S")

    changes_section = ""
    if changes:
        changes_section = ('<section class="sec"><h2>自动修正 <span class="cnt">（' + str(len(changes)) +
                           ' 项）</span></h2>' + _changes_html(changes) + '</section>')
    errs = review.get("errors") or []
    warns = review.get("warnings") or []
    findings_section = ""
    if errs or warns:
        findings_section = ('<section class="sec"><h2>错误与警告 <span class="cnt">（' + str(len(errs)) +
                            ' 错误 · ' + str(len(warns)) + ' 警告）</span></h2>' + findings_html + '</section>')

    n_fil = max(len(settings.get("filament_presets") or []),
                len((stats.get("filaments") or [])), len(sync.get("filament_checks") or []))
    fil_body = ('<div class="table-wrap"><table><thead><tr><th>#</th><th>切片耗材预设</th><th>材料</th><th class="num">用量</th>'
                '<th>打印机耗材（AMS / 外挂）</th><th class="ctr">核对</th></tr></thead><tbody>'
                + _filament_rows(job, sync) + '</tbody></table></div>')
    fold_filaments = _fold("耗材与匹配", f"{n_fil} 项 · {_fmt_g(weight)} g", fil_body)

    if sync and not sync.get("skipped") and sync.get("checked_at"):
        ntxt = _nozzle_summary(sync) or "喷嘴未报告"
        sync_meta = f"{sync.get('state_text') or sync.get('state') or '未知'} · 喷嘴 {ntxt}"
    else:
        sync_meta = "未同步"
    fold_sync = _fold("打印机同步", sync_meta, _sync_html(sync))

    checks = review.get("checks") or []
    fold_checks = _fold("检查明细", f"{len(checks)} 项", _checks_body(review)) if checks else ""
    wiki_ok = bool(wiki and wiki.get("ok"))
    wiki_meta = f"{len(wiki.get('pages') or [])} 篇" if wiki_ok else "未查到"
    fold_wiki = _fold("拓竹 Wiki 参考", wiki_meta, _wiki_html(wiki))

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>切片检查卡 · {esc(model_name)}</title>
<style>{CSS}</style>
</head>
<body>
<main class="card">
  <div class="bar"></div>
  <div class="pad">
    <div class="top">
      <span class="brand"><i></i>bambu-muse · 切片检查卡</span>
      <span class="pill {cls}">{esc(label)}</span>
    </div>
    <h1>{esc(model_name)}</h1>
    <p class="sub"><b>{esc(printer.get('label') or job.get('printer'))}</b> · {esc(process_name)} · {esc(plate_text)} · 尚未起打</p>
    <div class="hero">
      <div class="pv">{preview_html}</div>
      <div class="metrics">{metrics_html}</div>
    </div>
    {_quick_html(sync)}
  </div>

  {changes_section}
  {findings_section}

  <section class="sec folds">
    {fold_filaments}
    {fold_sync}
    {fold_checks}
    {fold_wiki}
  </section>

  <div class="foot">
    <span><b>job</b> {esc(job.get('job_id'))} · 生成于 {esc(gen)}</span>
    <span>bambu-muse {esc(__version__)} · 起打需再确认</span>
  </div>
</main>
</body>
</html>
"""
    out.write_text(html_doc, encoding="utf-8")
    meta = {
        "html": "card.html",
        "abs_path": str(out),
        "status": status,
        "status_label": label,
        "headline": report.get("headline") or label,
        "generated_at": gen,
    }
    return meta


def summary_markdown(job: dict) -> str:
    """给 Muse / 终端看的纯文本摘要（与卡片同源）。"""
    report = job.get("report") or {}
    stats = job.get("stats") or {}
    lines = [f"### 切片检查卡 · {job.get('input', {}).get('name', '')}",
             f"- 状态：{report.get('status_label') or (STATUS_META.get(report.get('status') or '', ('—',))[0])}（{report.get('headline') or ''}）",
             f"- 打印机：{job.get('printer')} · 工艺：{(job.get('settings') or {}).get('process_preset')}"]
    if (job.get("settings") or {}).get("plate") == 0:
        preview_plate = (report.get("preview") or {}).get("plate")
        hint = f"，图片仅展示第 {preview_plate} 盘" if preview_plate else ""
        lines.append(f"- 全部盘合计{hint}。预检时请指定要打印的盘号。")
    nozzle_txt = _nozzle_summary(report.get("sync") or {})
    if nozzle_txt:
        lines.append(f"- 喷嘴：{nozzle_txt}")
    if stats.get("predicted_time_s") or stats.get("weight_g") is not None:
        lines.append(f"- 预计时间：{format_duration(stats.get('predicted_time_s'))} · 耗材：{_fmt_g(stats.get('weight_g'))} g")
    mapping = report.get("ams_mapping") or {}
    if mapping:
        by_fil = {int(c.get("filament") or 0): c
                  for c in ((report.get("sync") or {}).get("filament_checks") or []) if c.get("slot") is not None}
        parts = []
        for k, v in sorted(mapping.items(), key=lambda kv: int(kv[0])):
            ck = by_fil.get(int(k)) or {}
            extra = _with_brand(ck.get("actual_material"), ck.get("actual_subtype"),
                                ck.get("actual_brand")) if ck else ""
            pt = ck.get("printer_temp") if ck else None
            if isinstance(pt, list) and len(pt) == 2:
                extra = (extra + " · " if extra else "") + f"{pt[0]}–{pt[1]}℃"
            label = ck.get("slot_label") or "?"
            parts.append(f"耗材 {k} → {label}" + (f"（{extra}）" if extra else "") + f"（slot {v}）")
        lines.append("- 槽位映射：" + "；".join(parts))
    changes = report.get("changes") or []
    if changes:
        lines.append("- 自动修正：")
        for c in changes:
            swap = ""
            if c.get("from") is not None or c.get("to") is not None:
                swap = f"（{c.get('from')} → {c.get('to')}）"
            lines.append(f"  - {c.get('title')}{swap}：{c.get('why')}")
    else:
        lines.append("- 自动修正：无")
    review = report.get("review") or {}
    for f in review.get("errors") or []:
        lines.append(f"- 错误：{f.get('title')}：{f.get('detail')}")
    for f in review.get("warnings") or []:
        lines.append(f"- 警告：{f.get('title')}：{f.get('detail')}")
    wiki = report.get("wiki") or {}
    if wiki.get("ok"):
        for p in wiki.get("pages") or []:
            lines.append(f"- Wiki：{p.get('title')} {p.get('url')}")
    card = report.get("card") or {}
    if card.get("abs_path"):
        lines.append(f"- 卡片：{card.get('abs_path')}")
    return "\n".join(lines)
