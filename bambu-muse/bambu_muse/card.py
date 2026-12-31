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


def _chips(trays: list[dict]) -> str:
    loaded = [t for t in trays if t.get("loaded")]
    if not loaded:
        return '<span class="muted">AMS 槽位都是空的</span>'
    out = []
    for t in loaded:
        remain = t.get("remain")
        rem = f"{remain}%" if isinstance(remain, int) and remain >= 0 else "余量未知"
        color = _safe_color(t.get("color"))
        label = f"{t.get('label', '?')} · {t.get('material', '?')}"
        if t.get("subtype"):
            label += f" {t['subtype']}"
        out.append(
            f'<span class="chip"><i class="dot" style="background:{color}"></i>'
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
            ams = f"<b>{esc(ck['slot_label'])}</b> · {esc(ck.get('actual_material') or '')}"
            if ck.get("actual_color"):
                ams += f' <i class="dot" style="background:{_safe_color(ck["actual_color"])}"></i>'
            remain = ck.get("remain")
            ams += f' <span class="muted">（余量 {remain}%）</span>' if isinstance(remain, int) and remain >= 0 else ""
            mark = _status_mark(bool(ck.get("material_match")))
            if ck.get("color_match") is False:
                mark += ' <span class="tag warn-tag">颜色不同</span>'
        elif sync and not sync.get("skipped") and sync.get("trays") is not None:
            ams = '<span class="muted">未匹配</span>'
            mark = _status_mark(False)
        else:
            ams = '<span class="muted">未同步</span>'
            mark = _status_mark(None, skipped=True)
        rows.append(
            "<tr>"
            f'<td class="num">{i}</td>'
            f'<td><i class="dot" style="background:{_safe_color(exp_color)}"></i>{esc(preset)}</td>'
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


def _checks_html(review: dict) -> str:
    checks = review.get("checks") or []
    if not checks:
        return ""
    items = []
    for c in checks:
        items.append(
            f'<li>{_status_mark(c.get("ok"), bool(c.get("skipped")))}'
            f'<span class="cl">{esc(c.get("label"))}</span>'
            f'<span class="cd">{esc(c.get("detail"))}</span></li>')
    return ('<details class="checks"><summary>检查明细（' + str(len(checks)) + ' 项）</summary>'
            '<ul>' + "".join(items) + "</ul></details>")


def _sync_html(sync: dict) -> str:
    if not sync or sync.get("skipped") or not sync.get("checked_at"):
        reason = (sync or {}).get("reason") or "未启用或没有取到打印机状态"
        return (f'<div class="note warn-note"><b>未同步打印机状态</b>'
                f'<span>{esc(reason)}。本次切片没有和打印机上的 AMS / 喷嘴核对，起打前请自行确认。</span></div>')
    nozzles = sync.get("nozzles") or []
    nozzle_txt = " + ".join(f"{n:g}" for n in nozzles) + " mm" if nozzles else "未报告"
    state = sync.get("state_text") or sync.get("state") or "未知"
    mism = sync.get("mismatches") or []
    nozzle_info = sync.get("nozzle") or {}
    nozzle_bad = bool(nozzle_info) and nozzle_info.get("match") is False
    summary = (
        '<div class="sync-line">'
        f'<span><em>状态</em>{esc(state)}</span>'
        f'<span><em>喷嘴</em>{esc(nozzle_txt)}</span>'
        f'<span><em>核对时间</em>{esc(sync.get("fetched_at") or sync.get("checked_at") or "—")}</span>'
        f'<span><em>AMS 槽位</em></span>'
        "</div>"
        f'<div class="chips">{_chips(sync.get("trays") or [])}</div>'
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
.warn-tag{background:#FDF3DC;color:#96660A}.auto-tag{background:#E4F7F5;color:#0E857D}
.sync-line{display:flex;flex-wrap:wrap;gap:6px 20px;font-size:13.5px;margin-bottom:9px}
.sync-line em{font-style:normal;color:#6A7C88;font-size:12px;margin-right:6px}
.chips{display:flex;flex-wrap:wrap;gap:7px}
.chip{display:inline-flex;align-items:center;gap:2px;border:1px solid #E3EAEE;border-radius:9px;padding:4px 9px;font-size:12.5px;background:#FAFCFC}
.chip b{font-weight:600;margin-left:4px}
.chip em{font-style:normal;color:#6A7C88;margin-left:6px;font-size:11.5px}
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
.fd,.why,.ws{color:#435866;font-size:13px;word-break:break-word}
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
details.checks{margin-top:4px}
details.checks summary{cursor:pointer;font-size:12.5px;color:#5B6E7B;outline:none;padding:4px 0}
details.checks ul{list-style:none;margin:6px 0 0;padding:0}
details.checks li{display:flex;gap:8px;align-items:flex-start;font-size:12.5px;padding:4px 0;border-bottom:1px dashed #EEF2F4}
details.checks .cl{font-weight:600;min-width:96px;color:#3C5160}
details.checks .cd{color:#5B6E7B;word-break:break-word}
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
    plate = settings.get("plate") or 1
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
    data_uri = _img_data_uri(preview_path)
    if data_uri:
        preview_html = f'<img src="{data_uri}" alt="切片预览图">'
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
    <p class="sub"><b>{esc(printer.get('label') or job.get('printer'))}</b> · {esc(process_name)} · 第 {esc(plate)} 盘 · 尚未起打</p>
    <div class="hero">
      <div class="pv">{preview_html}</div>
      <div class="metrics">{metrics_html}</div>
    </div>
  </div>

  <section class="sec">
    <h2>耗材与 AMS 匹配</h2>
    <table>
      <thead><tr><th>#</th><th>切片耗材预设</th><th>材料</th><th class="num">用量</th><th>打印机 AMS</th><th class="ctr">核对</th></tr></thead>
      <tbody>
{_filament_rows(job, sync)}
      </tbody>
    </table>
  </section>

  <section class="sec">
    <h2>打印机同步</h2>
    {_sync_html(sync)}
  </section>

  <section class="sec">
    <h2>自动修正 <span class="cnt">（{len(changes)} 项）</span></h2>
    {_changes_html(changes)}
  </section>

  <section class="sec">
    <h2>错误与警告 <span class="cnt">（{len(review.get('errors') or [])} 错误 · {len(review.get('warnings') or [])} 警告）</span></h2>
    {findings_html}
    {_checks_html(review)}
  </section>

  <section class="sec" style="padding-bottom:8px">
    <h2>拓竹 Wiki 参考</h2>
    {_wiki_html(wiki)}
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
    if stats.get("predicted_time_s") or stats.get("weight_g") is not None:
        lines.append(f"- 预计时间：{format_duration(stats.get('predicted_time_s'))} · 耗材：{_fmt_g(stats.get('weight_g'))} g")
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
