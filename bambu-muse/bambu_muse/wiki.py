"""拓竹官方 Wiki（wiki.bambulab.com）检索：搜索、读正文、按动作自动查一遍。

* 搜索走 wiki 自带的 GraphQL（pages.search），每次实时查。
* 正文抓取后解析成纯文本并落本地缓存（默认 7 天），避免重复下载大页面。
* 所有函数都不向外抛异常：wiki 查不到/断网时返回 ok=False + reason，绝不拦切片或起打。
"""
from __future__ import annotations

import hashlib
import html as _html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

from . import config as C

WIKI_BASE = "https://wiki.bambulab.com"
WIKI_HOST = "wiki.bambulab.com"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "bambu-muse/0.2 (+https://wiki.bambulab.com)")
_SEARCH_GQL = (
    "query Search($q: String!) { pages { search(query: $q) { "
    "results { id title path description locale } totalHits } } }"
)
_SKIP_TAGS = {"script", "style", "svg", "noscript", "template", "iframe", "head", "nav", "footer"}
_BLOCK_TAGS = {"p", "div", "section", "article", "tr", "table", "ul", "ol", "blockquote", "pre", "hr", "figure"}
_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _wcfg(cfg: dict) -> dict:
    return cfg.get("wiki") or {}


def enabled(cfg: dict) -> bool:
    return bool(_wcfg(cfg).get("enabled", True))


def default_lang(cfg: dict) -> str:
    lang = str(_wcfg(cfg).get("lang") or "zh").strip().lower()
    if lang in ("zh", "zh-cn", "zh-hans", "cn"):
        return "zh"
    return "en"


def _timeout(cfg: dict, override=None) -> float:
    try:
        return float(override if override is not None else (_wcfg(cfg).get("timeout_s") or 10))
    except (TypeError, ValueError):
        return 10.0


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def _request(url: str, *, data: bytes | None = None, headers: dict | None = None, timeout: float = 10.0) -> bytes:
    h = {"User-Agent": USER_AGENT, "Accept": "application/json, text/html;q=0.9,*/*;q=0.8"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _graphql(cfg: dict, query: str, variables: dict, timeout: float | None = None) -> dict:
    body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    raw = _request(WIKI_BASE + "/graphql", data=body,
                   headers={"Content-Type": "application/json"}, timeout=_timeout(cfg, timeout))
    return json.loads(raw.decode("utf-8", errors="replace"))


# --------------------------------------------------------------------------- #
# HTML → 文本
# --------------------------------------------------------------------------- #

class _ArticleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t in _SKIP_TAGS:
            self.skip += 1
            return
        if self.skip:
            return
        if t in _HEADING_TAGS:
            self.parts.append("\n\n## ")
        elif t == "li":
            self.parts.append("\n- ")
        elif t == "td" or t == "th":
            self.parts.append(" | ")
        elif t == "br":
            self.parts.append("\n")
        elif t in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in _SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if t in _HEADING_TAGS or t in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.skip or not data:
            return
        self.parts.append(data)


def _clean_text(raw: str) -> str:
    raw = _html.unescape(raw or "").replace("\u00a0", " ")
    lines: list[str] = []
    blank = False
    for line in raw.splitlines():
        s = re.sub(r"[ \t\r\f\v]+", " ", line).strip()
        if not s:
            if lines and not blank:
                lines.append("")
                blank = True
            continue
        s = s.replace("¶", "").strip()
        if not s or s in ("|", "-"):
            continue
        if s.startswith("## "):
            # 标题单独成段
            if lines and lines[-1] != "":
                lines.append("")
            lines.append("## " + s[3:].strip())
            lines.append("")
            blank = True
            continue
        if s.startswith("- "):
            s = "- " + s[2:].strip()
        if s == "-":
            continue
        lines.append(s)
        blank = False
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_article(html_text: str) -> dict:
    """从 wiki 文章页 HTML 里抽出标题、描述、更新时间与正文纯文本（不依赖第三方库）。"""
    html_text = html_text or ""
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.S | re.I)
    if m:
        title = _html.unescape(re.sub(r"\s+", " ", m.group(1)).strip())
        title = re.sub(r"\s*\|\s*Bambu Lab Wiki\s*$", "", title)
    desc = ""
    m = re.search(r'<meta[^>]+(?:name|property)="(?:description|og:description)"[^>]+content="([^"]*)"', html_text, re.I)
    if m:
        desc = _html.unescape(m.group(1)).strip()
    updated = ""
    m = re.search(r'updated-at="([^"]+)"', html_text)
    if m:
        updated = m.group(1)
    if not title:
        m = re.search(r'<page[^>]+title="([^"]*)"', html_text)
        if m:
            title = _html.unescape(m.group(1)).strip()
    body = ""
    m = re.search(r'<template\s+slot="contents"\s*>(.*?)</template>', html_text, re.S | re.I)
    if m:
        body = m.group(1)
    else:
        i = html_text.find('<div id="root">')
        body = html_text[i:] if i >= 0 else html_text
    parser = _ArticleText()
    try:
        parser.feed(body)
        parser.close()
    except Exception:  # noqa: BLE001
        pass
    text = _clean_text("".join(parser.parts))
    # 去掉顶部重复标题
    if text.startswith("## "):
        first, _, rest = text.partition("\n")
        if first[3:].strip().lower() == title.lower():
            text = rest.strip()
    return {"title": title, "description": desc, "updated_at": updated, "text": text}


# --------------------------------------------------------------------------- #
# 搜索 / 读页
# --------------------------------------------------------------------------- #

def page_url(locale: str, path: str) -> str:
    return f"{WIKI_BASE}/{locale}/{path.lstrip('/')}"


def normalize_url(path_or_url: str, lang: str) -> str:
    s = str(path_or_url or "").strip()
    if not s:
        raise ValueError("path_or_url 不能为空")
    if s.startswith("http://") or s.startswith("https://"):
        u = urllib.parse.urlsplit(s)
        if u.scheme != "https" or u.hostname != WIKI_HOST:
            raise ValueError("只允许读取 wiki.bambulab.com 的页面")
        return urllib.parse.urlunsplit(("https", WIKI_HOST, u.path, u.query, ""))
    s = s.lstrip("/")
    seg = s.split("/", 1)
    if len(seg) == 2 and seg[0] in ("zh", "en", "ja", "ko", "ru", "it", "fr", "es", "de", "tr", "pt-br", "pl", "nl", "cs", "hu", "uk"):
        return page_url(seg[0], seg[1])
    return page_url(lang or "zh", s)


def search(cfg: dict, query: str, lang: str | None = None, limit: int = 6, timeout: float | None = None) -> dict:
    """实时搜索拓竹 wiki。优先返回指定语言的条目；该语言没有结果时保留其它语言并标注。"""
    lang = (lang or default_lang(cfg)).lower()
    q = str(query or "").strip()
    base = {"query": q, "lang": lang, "checked_at": now_text(), "results": [], "total": 0}
    if not enabled(cfg):
        return {**base, "ok": False, "reason": "配置里 wiki.enabled=false"}
    if not q:
        return {**base, "ok": False, "reason": "query 不能为空"}
    try:
        data = _graphql(cfg, _SEARCH_GQL, {"q": q}, timeout=timeout)
        if data.get("errors"):
            msg = "; ".join(str(e.get("message")) for e in data["errors"][:2] if isinstance(e, dict))
            return {**base, "ok": False, "reason": f"wiki 搜索出错：{msg[:200]}"}
        s = ((data.get("data") or {}).get("pages") or {}).get("search") or {}
        raw = s.get("results") or []
        total = int(s.get("totalHits") or 0)
        items = []
        for r in raw:
            if not isinstance(r, dict) or not r.get("path"):
                continue
            loc = str(r.get("locale") or "").lower()
            items.append({
                "title": str(r.get("title") or "").strip(),
                "path": str(r.get("path") or "").lstrip("/"),
                "locale": loc,
                "url": page_url(loc or lang, str(r.get("path") or "")),
                "description": str(r.get("description") or "").strip(),
            })
        same = [x for x in items if x["locale"] == lang]
        picked = same if same else items
        picked = picked[:max(1, min(int(limit or 6), 20))]
        return {**base, "ok": True, "results": picked, "total": total,
                "lang_fallback": bool(items and not same)}
    except Exception as exc:  # noqa: BLE001
        return {**base, "ok": False, "reason": f"wiki 搜索失败：{type(exc).__name__}: {str(exc)[:160]}"}


def _cache_dir() -> Path:
    d = C.data_dir() / "wiki_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cache_ttl_s(cfg: dict) -> float:
    try:
        return float(_wcfg(cfg).get("cache_days") or 7) * 86400
    except (TypeError, ValueError):
        return 7 * 86400


def _read_cache(cfg: dict, url: str) -> dict | None:
    p = _cache_dir() / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:20] + ".json")
    if not p.is_file():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(obj, dict):
        return None
    try:
        age = time.time() - float(obj.get("fetched_ts") or 0)
    except (TypeError, ValueError):
        age = 1e12
    obj["cached"] = True
    obj["stale"] = age > _cache_ttl_s(cfg)
    return obj


def _write_cache(url: str, page: dict) -> None:
    p = _cache_dir() / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:20] + ".json")
    try:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({**page, "url": url, "fetched_ts": time.time()}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def read_page(cfg: dict, path_or_url: str, lang: str | None = None, max_chars: int = 8000,
              refresh: bool = False) -> dict:
    """读取 wiki 页面并转成纯文本（带本地缓存；断网时回退旧缓存）。"""
    lang = (lang or default_lang(cfg)).lower()
    base = {"ok": False, "lang": lang, "checked_at": now_text(), "cached": False}
    if not enabled(cfg):
        return {**base, "reason": "配置里 wiki.enabled=false"}
    try:
        url = normalize_url(path_or_url, lang)
    except ValueError as exc:
        return {**base, "reason": str(exc)}
    cached = _read_cache(cfg, url)
    if cached and not refresh and not cached.get("stale"):
        cached["ok"] = True
        cached["checked_at"] = now_text()
        cached["text"] = (cached.get("text") or "")[:max_chars]
        return {k: v for k, v in cached.items() if k not in ("fetched_ts",)}
    try:
        raw = _request(url, timeout=_timeout(cfg))
        art = extract_article(raw.decode("utf-8", errors="replace"))
        if not art["text"]:
            if cached and cached.get("text"):
                return {**{k: v for k, v in cached.items() if k != "fetched_ts"},
                        "ok": True, "checked_at": now_text(), "text": cached["text"][:max_chars],
                        "stale": True, "reason": "页面没有解析出正文，已用旧缓存"}
            return {**base, "url": url, "reason": "页面没有解析出正文（可能链接不对或站点改版）"}
        page = {"title": art["title"], "description": art["description"],
                "updated_at": art["updated_at"], "text": art["text"]}
        _write_cache(url, page)
        return {**base, "ok": True, "url": url, "cached": False, **page, "text": art["text"][:max_chars]}
    except urllib.error.HTTPError as exc:
        reason = f"wiki 页面返回 HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001
        reason = f"wiki 抓取失败：{type(exc).__name__}: {str(exc)[:160]}"
    if cached and cached.get("text"):
        return {**{k: v for k, v in cached.items() if k != "fetched_ts"},
                "ok": True, "checked_at": now_text(), "text": cached["text"][:max_chars],
                "stale": True, "reason": reason + "；已用旧缓存"}
    return {**base, "url": url, "reason": reason}


# --------------------------------------------------------------------------- #
# 按动作自动查一遍（切片 / 预检 / 起打 / 控制 / 状态）
# --------------------------------------------------------------------------- #

_TIP_HINT = re.compile(r"℃|°C|温度|建议|推荐|注意|确保|务必|不要|避免|设置|参数|层高|支撑|首层|热床|喷嘴|清洁|烘干|nozzle|temperature|recommend|avoid|note|setting|layer|support", re.I)


def _keywords(model: str, material: str) -> list[str]:
    kws: list[str] = []
    for v in (model, material):
        v = str(v or "").strip()
        if v:
            kws.append(v.upper())
            for tok in re.split(r"[\s\-_]+", v):
                if tok and len(tok) >= 2 and tok.upper() not in kws:
                    kws.append(tok.upper())
    return kws


def _snippet(text: str, kws: list[str], max_len: int = 420) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip() and not ln.startswith("## ")]
    hits = [ln for ln in lines if any(k in ln.upper() for k in kws)] if kws else []
    pick = hits[:3] if hits else lines[:3]
    out = " ".join(pick)
    if len(out) > max_len:
        out = out[:max_len - 1].rstrip() + "…"
    return out


def _tips(text: str, kws: list[str], max_tips: int = 3) -> list[str]:
    tips: list[str] = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("## ") or len(s) < 12 or len(s) > 180:
            continue
        if not _TIP_HINT.search(s):
            continue
        if kws and not any(k in s.upper() for k in kws):
            continue
        if s not in tips:
            tips.append(s)
        if len(tips) >= max_tips:
            break
    return tips


_MATERIAL_PAGE = {
    "PLA": "filament/pla", "PLA-CF": "filament/pla",
    "PETG": "filament/petg", "PETG-CF": "filament/petg",
    "ABS": "filament/abs", "ABS-GF": "filament/absgf",
    "PLA-PURE": "filament/pla-pure", "SUPPORT": "filament/support",
}


def _material_slug(material: str) -> str | None:
    mat = str(material or "").strip().upper().replace(" ", "-")
    if not mat:
        return None
    slug = _MATERIAL_PAGE.get(mat) or _MATERIAL_PAGE.get(mat.split("-")[0])
    return slug.rsplit("/", 1)[-1] if slug else None


def _search_pick(cfg: dict, query: str, lang: str, *, path_prefix: str | None = None,
                 path_contains: tuple[str, ...] | None = None, limit: int = 8):
    """搜一次并按路径约束挑第一条，返回 (条目|None, 错误文本)。"""
    res = search(cfg, query, lang=lang, limit=limit)
    if not res.get("ok"):
        return None, res.get("reason") or "搜索失败"
    for r in res.get("results") or []:
        pth = r["path"].lower()
        if path_prefix and not pth.startswith(path_prefix.lower()):
            continue
        if path_contains and not any(w.lower() in pth for w in path_contains):
            continue
        return r, ""
    return None, ""


def _action_plan(cfg: dict, action: str, lang: str, model: str, material: str):
    """按动作给出要查的 wiki 页面（优先官方栏目里的固定页，再按需搜索定位）。"""
    cands: list[dict] = []
    queries: list[str] = []
    errors: list[str] = []
    m = model.strip()

    def add_search(q: str, *, prefix=None, contains=None) -> None:
        queries.append(q)
        hit, err = _search_pick(cfg, q, lang, path_prefix=prefix, path_contains=contains, limit=10)
        if hit:
            cands.append({"locale": hit["locale"], "path": hit["path"], "via": "search", "query": q})
        elif err:
            errors.append(err)

    # 机型「首次打印」页：AMS 装料、检查打印板、外挂料盘 —— 切片前同步 / 预检 / 起打 / 暂停都适用
    if m and action in ("slice", "preflight", "print", "control"):
        add_search(f"{m} first print" if lang == "en" else f"{m} 首次打印",
                   prefix=f"{m.lower()}/", contains=("first-print",))
    # 耗材使用指南（固定栏目页：/filament/pla、/filament/petg…）
    if action in ("slice", "preflight"):
        slug = _material_slug(material)
        if slug:
            cands.append({"locale": lang, "path": f"filament/{slug}", "via": "direct", "query": ""})
        elif material:
            add_search(material, contains=("filament/",))
    if action == "print":
        add_search("print from Bambu Studio" if lang == "en" else "从 Bambu Studio 开始打印",
                   contains=("print-from-bambu-studio",))
    if action == "status":
        add_search(f"{m} troubleshooting" if lang == "en" else f"{m} 故障排查",
                   prefix=f"{m.lower()}/" if m else None, contains=("troubleshoot", "hms", "faq"))
    if not cands and action == "control":
        add_search("pause print" if lang == "en" else "暂停 打印")
    if not cands and not errors and action not in ("slice", "preflight", "print", "control", "status"):
        errors.append(f"未知动作：{action}")
    return cands, queries, errors


def advice(cfg: dict, action: str, *, model: str = "", material: str = "") -> dict:
    """按动作实时查一遍 wiki：返回最相关的 1–2 篇及摘录要点。永不抛错。"""
    action = str(action or "").strip().lower()
    lang = default_lang(cfg)
    base = {"ok": False, "action": action, "lang": lang, "checked_at": now_text(),
            "queries": [], "pages": [], "tips": []}
    if not enabled(cfg):
        return {**base, "reason": "配置里 wiki.enabled=false"}
    try:
        cands, queries, errors = _action_plan(cfg, action, lang, str(model or ""), str(material or ""))
        base["queries"] = queries
        if not cands:
            return {**base, "reason": errors[0] if errors else "没有找到可查的 wiki 页面"}
        try:
            max_pages = max(1, min(int(_wcfg(cfg).get("max_pages") or 2), 4))
        except (TypeError, ValueError):
            max_pages = 2
        kws = _keywords(model, material)
        pages: list[dict] = []
        tips: list[str] = []
        for cand in cands:
            if len(pages) >= max_pages:
                break
            loc = cand["locale"]
            url = page_url(loc, cand["path"])
            page = read_page(cfg, url, lang=lang, max_chars=7000)
            if not page.get("ok") and cand["via"] == "direct":
                # 目标语言没有这页时退到另一种语言（中文缺页概率低）
                other = "en" if loc == "zh" else "zh"
                url2 = page_url(other, cand["path"])
                page2 = read_page(cfg, url2, lang=other, max_chars=7000)
                if page2.get("ok"):
                    page, url, loc = page2, url2, other
            if not page.get("ok"):
                continue
            text = page.get("text") or ""
            pages.append({
                "title": page.get("title") or cand["path"],
                "url": url,
                "locale": loc,
                "via": cand["via"],
                "query": cand["query"],
                "snippet": _snippet(text, kws),
                "updated_at": page.get("updated_at") or "",
                "cached": bool(page.get("cached")),
            })
            for t in _tips(text, kws, max_tips=2):
                if t not in tips and len(tips) < 3:
                    tips.append(t)
        if not pages:
            return {**base, "reason": errors[0] if errors else "wiki 页面抓取失败"}
        return {**base, "ok": True, "pages": pages, "tips": tips,
                "reason": ("部分搜索失败：" + errors[0]) if errors else ""}
    except Exception as exc:  # noqa: BLE001
        return {**base, "reason": f"wiki 自动查询异常：{type(exc).__name__}: {str(exc)[:140]}"}


def ping(cfg: dict) -> dict:
    """doctor 用：能否正常搜索。"""
    r = search(cfg, "Bambu Studio", limit=1, timeout=6)
    return {"ok": bool(r.get("ok")), "reason": r.get("reason", ""),
            "detail": (f"可访问（{r.get('total', 0)} 条命中）" if r.get("ok") else r.get("reason", ""))}
