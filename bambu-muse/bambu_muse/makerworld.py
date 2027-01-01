"""MakerWorld 公开目录、打印配置选择与 3MF 下载。不会启动切片或打印。"""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

from . import makerworld_engine, makerworld_file, makerworld_http as http
from .makerworld_http import MakerWorldError

_SITES = {"cn": "makerworld.com.cn", "global": "makerworld.com"}
_MODEL = re.compile(r"/(?:[a-z]{2}(?:-[a-z]{2,4})?/)?models/([1-9][0-9]{0,14})(?:-[^/]*)?/?", re.I)


def _region(cfg: dict, region) -> str:
    if region is None:
        region = (cfg.get("makerworld") or {}).get("region", "cn")
    if region not in ("cn", "global"):
        raise MakerWorldError("region 应为 cn（国内站）或 global（国际站）。")
    return region


def _id(value, name: str) -> int:
    if type(value) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,14}", str(value)):
        raise MakerWorldError(f"{name} 应为正整数。")
    return int(value)


def _parse(cfg: dict, model, region) -> tuple[str, int, int | None]:
    if type(model) not in (int, str):
        raise MakerWorldError("请提供 MakerWorld 模型链接或模型 ID。")
    raw = str(model).strip()
    if raw.isdecimal():
        return _region(cfg, region), _id(raw, "模型 ID"), None
    # 只提取站点和数字编号，永远不直接访问用户交来的网址。
    try:
        if len(raw) > 4096 or re.search(r"[\x00-\x20\x7f\\]", raw):
            raise ValueError
        url = urlsplit(raw)
        host = (url.hostname or "").removeprefix("www.")
        site = next((k for k, v in _SITES.items() if v == host), None)
        match = _MODEL.fullmatch(url.path)
        if not (url.scheme == "https" and site and url.username is None and url.port in (None, 443) and match):
            raise ValueError
    except ValueError:
        raise MakerWorldError("请提供 MakerWorld 的 HTTPS 模型页链接（/models/模型ID）或纯数字模型 ID。") from None
    if region is not None and _region(cfg, region) != site:
        raise MakerWorldError("指定的 region 与 MakerWorld 链接站点不一致。")
    ids = set()
    for part in (url.query, url.fragment):
        for key, value in parse_qsl(part, keep_blank_values=True):
            if key.lower() in ("profileid", "instanceid", "instance_id"):
                ids.add(_id(value, "链接中的打印配置 ID"))
    fragment = unquote(url.fragment).split("&", 1)[0]
    if fragment.lower().startswith("profileid-"):
        ids.add(_id(fragment.split("-", 1)[1], "链接中的打印配置 ID"))
    if len(ids) > 1:
        raise MakerWorldError("链接包含不同的打印配置 ID，请重新选择。")
    return site, int(match[1]), ids.pop() if ids else None


def _text(value) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c if c.isprintable() else " " for c in value[:512]).split())[:200]


def _number(value):
    if type(value) in (int, float) and 0 <= value < 10**15:
        return value
    return None


def _obj(value) -> dict:
    return value if isinstance(value, dict) else {}


def _summary(row: dict, region: str) -> dict:
    design = _id(row.get("id"), "MakerWorld 模型 ID")
    language = "zh" if region == "cn" else "en"
    slug = _text(row.get("slug"))
    suffix = "-" + quote(slug, safe="") if slug else ""
    url = f"https://{_SITES[region]}/{language}/models/{design}{suffix}"
    return {"design_id": design, "url": url, "title": _text(row.get("title")) or str(design),
            "author": _text(_obj(row.get("designCreator")).get("name")),
            "license": _text(row.get("license")), "downloads": _number(row.get("downloadCount"))}


def search(cfg: dict, query: str, *, region=None, limit=6, offset=0) -> dict:
    region = _region(cfg, region)
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 120 or not query.strip().isprintable():
        raise MakerWorldError("请提供 1 到 120 个字符的搜索关键词。")
    if type(limit) is not int or not 1 <= limit <= 20 or type(offset) is not int or not 0 <= offset <= 10000:
        raise MakerWorldError("limit 应为 1 到 20 的整数，offset 应为 0 到 10000 的整数。")
    params = urlencode({"keyword": query.strip(), "limit": limit, "offset": offset})
    data = http.get_json(cfg, region, "search-service/select/design2?" + params)
    rows = data.get("hits")
    if not isinstance(rows, list):
        raise MakerWorldError("MakerWorld 搜索结果格式异常。")
    results = [_summary(_obj(row), region) for row in rows[:limit]]
    return {"ok": True, "region": region, "query": query.strip(), "offset": offset,
            "total": _number(data.get("total")) or len(results), "results": results}


def _profile(row: dict, default_id) -> dict:
    # 分享链接的 #profileId-... 对应 instances[].id；profileId 是另一个字段。
    iid = _id(row.get("id"), "MakerWorld 打印配置 ID")
    model_info = _obj(_obj(row.get("extention")).get("modelInfo"))
    others = model_info.get("otherCompatibility")
    printers = []
    for machine in [model_info.get("compatibility"), *(others if isinstance(others, list) else [])]:
        name = _text(_obj(machine).get("devProductName"))
        if name and name not in printers:
            printers.append(name)
    plates = model_info.get("plates")
    return {"instance_id": iid, "title": _text(row.get("title")) or str(iid),
            "default": default_id in (iid, str(iid)) or row.get("isDefault") is True,
            "author": _text(_obj(row.get("instanceCreator")).get("name")),
            "printers": printers, "nozzle_mm": _number(_obj(model_info.get("compatibility")).get("nozzleDiameter")),
            "need_ams": row.get("needAms") if isinstance(row.get("needAms"), bool) else None,
            "plate_count": len(plates) if isinstance(plates, list) else None,
            "weight_g": _number(row.get("weight")), "time_s": _number(row.get("prediction")),
            "size_bytes": _number(_obj(model_info.get("f3mf")).get("size"))}


def info(cfg: dict, model, *, region=None) -> dict:
    site, design, selected = _parse(cfg, model, region)
    data = http.get_json(cfg, site, f"design-service/design/{design}")
    summary = _summary(data, site)
    if summary["design_id"] != design or not isinstance(data.get("instances"), list):
        raise MakerWorldError("MakerWorld 返回的模型编号或打印配置列表异常。")
    profiles = [_profile(_obj(row), data.get("defaultInstanceId")) for row in data["instances"]]
    ids = {p["instance_id"] for p in profiles}
    if len(ids) != len(profiles):
        raise MakerWorldError("MakerWorld 返回了重复的打印配置编号。")
    if selected is not None and selected not in ids:
        raise MakerWorldError("链接里的打印配置不属于此模型或已下架，请用模型 ID 重新查看配置。")
    return {"ok": True, "region": site, **summary, "selected_instance_id": selected, "profiles": profiles}


def download(cfg: dict, model, *, region=None, instance_id=None) -> dict:
    explicit = _id(instance_id, "instance_id") if instance_id is not None else None
    details = info(cfg, model, region=region)
    profiles = details["profiles"]
    linked = details["selected_instance_id"]
    if explicit and linked and explicit != linked:
        raise MakerWorldError("instance_id 与链接选择的打印配置不一致，请只指定一个配置。")
    if not profiles:
        raise MakerWorldError("该模型没有可下载的 3MF 打印配置。")
    iid = explicit or linked
    if not iid and len(profiles) > 1:
        return {**details, "ok": False, "needs_selection": True,
                "reason": "该模型有多个打印配置，请从列表选择 instance_id 后下载。"}
    iid = iid or profiles[0]["instance_id"]
    profile = next((p for p in profiles if p["instance_id"] == iid), None)
    if not profile:
        raise MakerWorldError("指定的 instance_id 不属于此模型，请按配置列表选择。")
    max_bytes = http.setting(cfg, "max_mb", 256, 2048) * 1024 * 1024
    if (profile["size_bytes"] or 0) > max_bytes:
        raise MakerWorldError(f"该配置的 3MF 超过下载上限（{max_bytes // 1024**2} MiB）。")
    site = details["region"]
    args = {"design_id": details["design_id"], "instance_id": iid, "max_bytes": max_bytes}
    try:
        if site == "global" and not (cfg.get("makerworld") or {}).get("global_token_file"):
            saved = makerworld_engine.download(cfg, **args)
        else:
            saved = http.download(cfg, region=site, **args)
    except (makerworld_engine.EngineDownloadError, makerworld_file.ModelError) as exc:
        raise MakerWorldError(str(exc)) from None
    return {**{k: details[k] for k in ("ok", "region", "design_id", "url", "title", "author", "license")},
            "instance_id": iid, "profile": profile, **saved,
            "slice_args": {"model_path": saved["model_path"], "arrange": False}}
