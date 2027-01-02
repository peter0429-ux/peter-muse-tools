"""看视频能力（只读远端接口，截帧时写本地 jpg）：解析链接/分享文本、提取 AI 字幕、按需截帧。

- 字幕：调用 x/web-interface/view 与 x/player/wbi/v2。B 站 AI 字幕需要登录 Cookie；
  未登录时正常返回视频信息，并标注 subtitle.available=false, reason="login_required"。
- 截帧：默认不截帧（frames=null）；传入 at 或 frames 时按需截帧（最多 8 帧）：
  优先用本机 ffmpeg 抽 DASH 480p 帧；未安装或抽帧失败时整批回退至免登录 videoshot 雪碧图裁剪。
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from PIL import Image

from . import config
from .bridge import parse_video_ref
from .common import account_brief, cred_site, require_creds
from .errors import ApiError, BiliMuseError, InputError
from .http import BiliClient, UA

VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
PLAYER_V2_URL = "https://api.bilibili.com/x/player/wbi/v2"
PLAYURL_URL = "https://api.bilibili.com/x/player/playurl"
VIDEOSHOT_URL = "https://api.bilibili.com/x/player/videoshot"

MAX_FRAMES = 8
FFMPEG_ENV = "BILI_MUSE_FFMPEG"
FFMPEG_TIMEOUT = 40
WEB_REFERER = "https://www.bilibili.com/"


def _ensure_https(url: str | None) -> str:
    text = str(url or "").strip()
    if text.startswith("//"):
        return "https:" + text
    return text


def _format_timestamp(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _parse_time_token(token) -> float:
    if isinstance(token, bool):
        raise InputError(f"无效的时间点：{token!r}")
    if isinstance(token, (int, float)):
        val = float(token)
        if val < 0:
            raise InputError(f"时间点不能为负数：{token!r}")
        return round(val, 3)

    text = str(token or "").strip()
    if not text:
        raise InputError("时间点不能为空")
    if ":" not in text:
        try:
            val = float(text)
        except ValueError as exc:
            raise InputError(
                f"无法解析时间点：{token!r}",
                hint="支持秒数（如 12.5）、mm:ss（如 01:30）或 hh:mm:ss（如 1:02:03）",
            ) from exc
        if val < 0:
            raise InputError(f"时间点不能为负数：{token!r}")
        return round(val, 3)

    parts = text.split(":")
    if len(parts) not in (2, 3):
        raise InputError(
            f"无法解析时间点：{token!r}",
            hint="支持秒数（如 12.5）、mm:ss（如 01:30）或 hh:mm:ss（如 1:02:03）",
        )
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise InputError(
            f"无法解析时间点：{token!r}",
            hint="支持秒数（如 12.5）、mm:ss（如 01:30）或 hh:mm:ss（如 1:02:03）",
        ) from exc
    if any(n < 0 for n in nums):
        raise InputError(f"时间点不能为负数：{token!r}")
    if len(nums) == 2:
        minutes, seconds = nums
        if seconds >= 60:
            raise InputError(f"时间点秒数应小于 60：{token!r}")
        return round(minutes * 60 + seconds, 3)
    hours, minutes, seconds = nums
    if minutes >= 60 or seconds >= 60:
        raise InputError(f"时间点分/秒应小于 60：{token!r}")
    return round(hours * 3600 + minutes * 60 + seconds, 3)


def parse_timestamps(at=None, frames: int = 0, duration: float = 0.0) -> list[float]:
    """解析截帧时间点：at（列表或逗号分隔字符串）与 frames（均匀取样张数）互斥，上限 8 帧。"""
    if isinstance(frames, bool):
        raise InputError("frames 必须是整数（0–8）")
    try:
        frames_int = int(frames or 0)
    except (TypeError, ValueError) as exc:
        raise InputError(f"frames 必须是整数，收到：{frames!r}") from exc
    if frames_int < 0:
        raise InputError(f"frames 不能为负数，收到：{frames_int}")

    has_at = False
    raw_tokens: list = []
    if at is not None:
        if isinstance(at, str):
            raw_tokens = [p for p in re.split(r"[,，\s]+", at.strip()) if p]
        elif isinstance(at, (list, tuple)):
            for item in at:
                if item is None:
                    continue
                if isinstance(item, str):
                    raw_tokens.extend(p for p in re.split(r"[,，\s]+", item.strip()) if p)
                else:
                    raw_tokens.append(item)
        else:
            raw_tokens = [at]
        has_at = len(raw_tokens) > 0

    if has_at and frames_int > 0:
        raise InputError(
            "不能同时指定 at 与 frames",
            hint="指定具体时间点用 --at（如 00:05,01:30），均匀采样用 --frames N（1–8）",
        )
    if not has_at and frames_int == 0:
        return []

    if frames_int > 0:
        if frames_int > MAX_FRAMES:
            raise InputError(
                f"单次最多截取 {MAX_FRAMES} 帧，当前请求 {frames_int} 帧",
                hint=f"把 --frames 控制在 1–{MAX_FRAMES} 之间",
            )
        if duration <= 0:
            raise InputError("视频时长未知或为 0，无法按均匀间隔截帧，请改用 --at 指定秒数")
        return [round(duration * (i + 0.5) / frames_int, 3) for i in range(frames_int)]

    result: list[float] = []
    seen: set[float] = set()
    for tok in raw_tokens:
        t = _parse_time_token(tok)
        if duration > 0 and t > duration:
            raise InputError(
                f"时间点 {tok!r}（{t}s）超出当前分 P 时长 {duration}s",
                hint=f"时间点范围应在 0 到 {duration}s 之间",
            )
        if t not in seen:
            seen.add(t)
            result.append(t)
    if len(result) > MAX_FRAMES:
        raise InputError(
            f"单次最多截取 {MAX_FRAMES} 帧，当前指定了 {len(result)} 个时间点",
            hint=f"每次最多传 {MAX_FRAMES} 个时间点",
        )
    return result


def find_ffmpeg() -> str | None:
    """探测可用 ffmpeg：BILI_MUSE_FFMPEG（无效时直接报错）→ PATH → 可选 imageio_ffmpeg。"""
    custom = (os.environ.get(FFMPEG_ENV) or "").strip()
    if custom:
        p = Path(custom).expanduser()
        if p.is_file():
            return str(p)
        resolved = shutil.which(custom)
        if resolved:
            return resolved
        raise InputError(
            f"环境变量 {FFMPEG_ENV} 指向的 ffmpeg 不可用：{custom!r}",
            hint=f"确认路径指向有效的 ffmpeg 可执行文件，或取消设置 {FFMPEG_ENV} 改用自动探测/雪碧图回退",
        )

    found = shutil.which("ffmpeg")
    if found:
        return found

    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return str(exe)
    except Exception:
        pass
    return None


def _is_ai_subtitle(item: dict) -> bool:
    lan = str(item.get("lan") or "").strip().lower()
    lan_doc = str(item.get("lan_doc") or "")
    if lan.startswith("ai-"):
        return True
    if "自动" in lan_doc or "ai" in lan_doc.lower():
        return True
    return bool(item.get("ai_type"))


def _select_subtitle(subtitles: list[dict], lang: str | None) -> dict:
    if lang is not None and str(lang).strip():
        query = str(lang).strip().casefold()
        for s in subtitles:
            if str(s.get("lan") or "").strip().casefold() == query:
                return s
        for s in subtitles:
            lan = str(s.get("lan") or "").strip().casefold()
            doc = str(s.get("lan_doc") or "").strip().casefold()
            if lan.startswith(query) or query in doc:
                return s
        avail = "、".join(
            f"{s.get('lan') or '?'}（{s.get('lan_doc') or ''}）" for s in subtitles
        )
        raise InputError(
            f"未找到匹配语言 {lang!r} 的字幕",
            hint=f"该视频可用字幕：{avail}",
        )

    # 默认语言优先级：ai-zh > 其他中文 ai-* > 手动中文 zh* > 其他 ai-* > 第一条
    def _rank(item: dict) -> tuple[int, int]:
        lan = str(item.get("lan") or "").strip().lower()
        doc = str(item.get("lan_doc") or "")
        is_ai = _is_ai_subtitle(item)
        is_zh = ("zh" in lan) or ("中" in doc)
        if lan == "ai-zh":
            return (0, 0)
        if is_ai and is_zh:
            return (1, 0)
        if is_zh:
            return (2, 0)
        if is_ai:
            return (3, 0)
        return (4, 0)

    return min(subtitles, key=_rank)


def _fetch_subtitle(
    client: BiliClient,
    bvid: str,
    cid: int,
    *,
    lang: str | None,
    has_creds: bool,
) -> dict:
    pdata = client.data(
        "GET",
        PLAYER_V2_URL,
        params={"bvid": bvid, "cid": cid},
        wbi=True,
        use_cookies=has_creds,
    )
    pdata = pdata if isinstance(pdata, dict) else {}
    sub_block = pdata.get("subtitle") if isinstance(pdata.get("subtitle"), dict) else {}
    raw_list = sub_block.get("subtitles") if isinstance(sub_block.get("subtitles"), list) else []
    sub_list = [s for s in raw_list if isinstance(s, dict)]
    need_login = bool(pdata.get("need_login_subtitle"))
    available_languages = [
        {
            "lan": str(s.get("lan") or ""),
            "lan_doc": str(s.get("lan_doc") or ""),
            "is_ai": _is_ai_subtitle(s),
        }
        for s in sub_list
    ]

    if not sub_list:
        if not has_creds or need_login:
            return {
                "available": False,
                "reason": "login_required",
                "need_login": True,
                "available_languages": [],
                "hint": "B 站 AI 字幕需要登录 Cookie 才会返回：请先执行 bili-muse login qr / login cookie 登录后再试",
            }
        return {
            "available": False,
            "reason": "none",
            "need_login": False,
            "available_languages": [],
            "hint": "该视频暂无可用字幕（可能未生成 AI 字幕、无语音内容，或登录态已过期）",
        }

    chosen = _select_subtitle(sub_list, lang)
    lan = str(chosen.get("lan") or "")
    lan_doc = str(chosen.get("lan_doc") or "")
    is_ai = _is_ai_subtitle(chosen)
    source = "ai" if is_ai else "manual"
    sub_url = _ensure_https(chosen.get("subtitle_url"))
    if not sub_url:
        return {
            "available": False,
            "reason": "empty",
            "need_login": False,
            "language": lan,
            "language_doc": lan_doc,
            "is_ai": is_ai,
            "source": source,
            "available_languages": available_languages,
            "hint": "字幕条目缺少 subtitle_url",
        }

    raw_bytes = client.get_bytes(sub_url, headers={"Referer": WEB_REFERER}, use_cookies=False)
    try:
        sub_json = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ApiError("字幕文件不是有效的 UTF-8 JSON", detail=str(exc)) from exc
    body = sub_json.get("body") if isinstance(sub_json, dict) else None
    if not isinstance(body, list):
        body = []

    segments: list[dict] = []
    for row in body:
        if not isinstance(row, dict):
            continue
        content = str(row.get("content") or "").strip()
        if not content:
            continue
        try:
            start = round(float(row.get("from", 0.0)), 3)
        except (TypeError, ValueError):
            start = 0.0
        try:
            end = round(float(row.get("to", start)), 3)
        except (TypeError, ValueError):
            end = start
        segments.append({"from": start, "to": end, "content": content})

    if not segments:
        return {
            "available": False,
            "reason": "empty",
            "need_login": False,
            "language": lan,
            "language_doc": lan_doc,
            "is_ai": is_ai,
            "source": source,
            "available_languages": available_languages,
            "hint": "字幕文件内容为空",
        }

    return {
        "available": True,
        "language": lan,
        "language_doc": lan_doc,
        "is_ai": is_ai,
        "source": source,
        "segment_count": len(segments),
        "text": "\n".join(seg["content"] for seg in segments),
        "segments": segments,
        "available_languages": available_languages,
    }


def _pick_dash_video_urls(play_data: dict) -> list[str]:
    dash = play_data.get("dash") if isinstance(play_data, dict) else None
    videos = dash.get("video") if isinstance(dash, dict) else None
    if not isinstance(videos, list) or not videos:
        return []
    candidates = [v for v in videos if isinstance(v, dict)]
    if not candidates:
        return []

    def _score(v: dict) -> tuple[int, int, int]:
        codec = str(v.get("codecs") or "").lower()
        prefer_avc = 1 if codec.startswith("avc1") else 0
        height = int(v.get("height") or 0)
        bw = int(v.get("bandwidth") or 0)
        return (prefer_avc, height, bw)

    best = max(candidates, key=_score)
    urls: list[str] = []
    for key in ("baseUrl", "base_url"):
        u = best.get(key)
        if isinstance(u, str) and u.strip():
            urls.append(u.strip())
    for key in ("backupUrl", "backup_url"):
        bu = best.get(key)
        if isinstance(bu, list):
            for u in bu:
                if isinstance(u, str) and u.strip() and u.strip() not in urls:
                    urls.append(u.strip())
    return urls


def _frame_path(dest_dir: Path, bvid: str, page_num: int, t: float) -> Path:
    return dest_dir / f"{bvid}_p{page_num}_{t:07.2f}s.jpg"


def _capture_frames_ffmpeg(
    client: BiliClient,
    bvid: str,
    cid: int,
    page_num: int,
    timestamps: list[float],
    dest_dir: Path,
    ffmpeg_bin: str,
    *,
    has_creds: bool,
) -> dict | None:
    try:
        play_data = client.data(
            "GET",
            PLAYURL_URL,
            params={"bvid": bvid, "cid": cid, "qn": 32, "fnval": 16, "fourk": 1},
            use_cookies=has_creds,
        )
    except BiliMuseError:
        return None
    urls = _pick_dash_video_urls(play_data if isinstance(play_data, dict) else {})
    if not urls:
        return None

    created: list[Path] = []
    items: list[dict] = []
    headers_arg = f"Referer: {WEB_REFERER}\r\nUser-Agent: {UA}\r\n"

    for idx, t in enumerate(timestamps, 1):
        out_path = _frame_path(dest_dir, bvid, page_num, t)
        ok_frame = False
        width = height = 0
        for stream_url in urls:
            try:
                out_path.unlink()
            except FileNotFoundError:
                pass
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel", "error",
                "-nostdin",
                "-y",
                "-headers", headers_arg,
                "-ss", f"{t:.3f}",
                "-i", stream_url,
                "-frames:v", "1",
                "-q:v", "2",
                str(out_path),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=FFMPEG_TIMEOUT,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                try:
                    with Image.open(out_path) as im:
                        width, height = im.size
                    ok_frame = True
                    break
                except Exception:
                    continue

        if not ok_frame:
            for p in created:
                try:
                    p.unlink()
                except OSError:
                    pass
            try:
                out_path.unlink()
            except OSError:
                pass
            return None

        created.append(out_path)
        items.append({
            "index": idx,
            "requested_seconds": t,
            "actual_seconds": t,
            "seconds": t,
            "time": _format_timestamp(t),
            "path": str(out_path),
            "width": width,
            "height": height,
            "method": "ffmpeg",
        })

    return {
        "requested": timestamps,
        "method": "ffmpeg",
        "ffmpeg": ffmpeg_bin,
        "items": items,
        "low_res": False,
    }


def _capture_frames_videoshot(
    client: BiliClient,
    bvid: str,
    cid: int,
    page_num: int,
    duration: float,
    timestamps: list[float],
    dest_dir: Path,
    *,
    fallback_from_ffmpeg: bool = False,
) -> dict:
    vs = client.data(
        "GET",
        VIDEOSHOT_URL,
        params={"bvid": bvid, "cid": cid, "index": 1},
        use_cookies=False,
    )
    if not isinstance(vs, dict):
        raise ApiError(
            "videoshot 雪碧图接口返回异常",
            hint=f"可安装 ffmpeg 或设置环境变量 {FFMPEG_ENV} 后重试高清截帧",
        )
    images = [u for u in (vs.get("image") or []) if isinstance(u, str) and u.strip()]
    if not images:
        raise ApiError(
            "该视频没有可用的 videoshot 雪碧图，且无法用 ffmpeg 截帧",
            hint=f"安装 ffmpeg 并加入 PATH，或设置环境变量 {FFMPEG_ENV} 后重试",
        )
    x_len = max(1, int(vs.get("img_x_len") or 10))
    y_len = max(1, int(vs.get("img_y_len") or 10))
    x_size = max(1, int(vs.get("img_x_size") or 160))
    y_size = max(1, int(vs.get("img_y_size") or 90))
    per_sheet = x_len * y_len
    raw_index = vs.get("index") if isinstance(vs.get("index"), list) else []
    index_vals: list[float] = []
    for v in raw_index:
        try:
            index_vals.append(float(v))
        except (TypeError, ValueError):
            pass

    sheet_cache: dict[int, Image.Image] = {}
    items: list[dict] = []
    try:
        for idx, t in enumerate(timestamps, 1):
            if index_vals:
                cell_global = min(range(len(index_vals)), key=lambda i: abs(index_vals[i] - t))
                actual_sec = round(index_vals[cell_global], 3)
            else:
                total_cells = len(images) * per_sheet
                if duration > 0 and total_cells > 1:
                    cell_global = int(round((t / duration) * (total_cells - 1)))
                else:
                    cell_global = 0
                cell_global = max(0, min(cell_global, total_cells - 1))
                actual_sec = t

            sheet_idx = min(cell_global // per_sheet, len(images) - 1)
            cell = cell_global % per_sheet
            col = cell % x_len
            row = cell // x_len

            sheet_img = sheet_cache.get(sheet_idx)
            if sheet_img is None:
                raw_img = client.get_bytes(
                    _ensure_https(images[sheet_idx]),
                    headers={"Referer": WEB_REFERER},
                    use_cookies=False,
                )
                sheet_img = Image.open(io.BytesIO(raw_img)).convert("RGB")
                sheet_cache[sheet_idx] = sheet_img

            left = col * x_size
            top = row * y_size
            right = min(left + x_size, sheet_img.width)
            bottom = min(top + y_size, sheet_img.height)
            if right <= left or bottom <= top:
                raise ApiError(
                    f"雪碧图裁剪坐标越界（sheet={sheet_idx}, cell={cell}）",
                    hint=f"可安装 ffmpeg 或设置 {FFMPEG_ENV} 改用高清截帧",
                )

            out_path = _frame_path(dest_dir, bvid, page_num, t)
            crop = sheet_img.crop((left, top, right, bottom))
            crop.save(out_path, format="JPEG", quality=90)
            items.append({
                "index": idx,
                "requested_seconds": t,
                "actual_seconds": actual_sec,
                "seconds": actual_sec,
                "time": _format_timestamp(actual_sec),
                "path": str(out_path),
                "width": crop.width,
                "height": crop.height,
                "method": "videoshot",
            })
    finally:
        for im in sheet_cache.values():
            try:
                im.close()
            except Exception:
                pass

    out = {
        "requested": timestamps,
        "method": "videoshot",
        "ffmpeg": None,
        "items": items,
        "low_res": True,
    }
    if fallback_from_ffmpeg:
        out["fallback_from_ffmpeg"] = True
    return out


def watch_video(
    video: str,
    *,
    lang: str | None = None,
    page: int | None = None,
    at=None,
    frames: int = 0,
    out_dir: str | None = None,
    account: str | None = None,
) -> dict:
    """解析视频链接/分享文本，返回视频元数据、AI 字幕，以及（按需）截取的画面文件。"""
    ref = parse_video_ref(video)

    if page is not None:
        if isinstance(page, bool):
            raise InputError("page 必须是正整数")
        try:
            page_explicit = int(page)
        except (TypeError, ValueError) as exc:
            raise InputError(f"page 必须是正整数，收到：{page!r}") from exc
        if page_explicit < 1:
            raise InputError("page 必须大于等于 1")
    else:
        page_explicit = None

    acct = config.resolve_account(account)
    if acct is not None:
        creds = require_creds(str(acct["id"]))
        site = cred_site(creds)
        client = BiliClient(creds["cookies"], site=site)
    else:
        creds = None
        site = config.SITE_CN
        client = BiliClient({}, site=site)

    try:
        view_params = {"bvid": ref["bvid"]} if ref["kind"] == "bvid" else {"aid": ref["aid"]}
        view = client.data("GET", VIEW_URL, params=view_params, use_cookies=bool(creds))
        if not isinstance(view, dict):
            raise ApiError("视频信息接口返回结构异常")

        bvid = str(view.get("bvid") or ref.get("bvid") or "")
        aid = view.get("aid") or ref.get("aid")
        raw_pages = view.get("pages") if isinstance(view.get("pages"), list) else []
        pages = []
        for idx, p in enumerate(raw_pages, 1):
            if not isinstance(p, dict):
                continue
            dim = p.get("dimension") if isinstance(p.get("dimension"), dict) else {}
            pages.append({
                "page": int(p.get("page") or idx),
                "cid": p.get("cid"),
                "part": str(p.get("part") or ""),
                "duration": int(p.get("duration") or 0),
                "width": dim.get("width"),
                "height": dim.get("height"),
            })

        chosen_page = page_explicit or ref.get("page") or 1
        if pages:
            if chosen_page < 1 or chosen_page > len(pages):
                raise InputError(
                    f"分 P 超出范围：请求第 {chosen_page} P，该视频共 {len(pages)} P",
                    hint=f"请传入 1 到 {len(pages)} 之间的 --page",
                )
            selected = pages[chosen_page - 1]
            cid = selected.get("cid") or view.get("cid")
            page_duration = float(selected.get("duration") or view.get("duration") or 0)
        else:
            if chosen_page != 1:
                raise InputError(f"该视频没有分 P 列表，无法选择第 {chosen_page} P")
            cid = view.get("cid")
            page_duration = float(view.get("duration") or 0)

        if not cid:
            raise ApiError("视频信息缺少 cid，无法获取字幕或画面")

        timestamps = parse_timestamps(at=at, frames=frames, duration=page_duration)
        subtitle = _fetch_subtitle(client, bvid, int(cid), lang=lang, has_creds=bool(creds))

        frames_result = None
        if timestamps:
            dest_dir = Path(out_dir).expanduser() if out_dir else (config.frames_dir() / (bvid or f"av{aid}"))
            dest_dir.mkdir(parents=True, exist_ok=True)
            ffmpeg_bin = find_ffmpeg()
            fallback = False
            if ffmpeg_bin:
                frames_result = _capture_frames_ffmpeg(
                    client, bvid, int(cid), chosen_page, timestamps, dest_dir, ffmpeg_bin,
                    has_creds=bool(creds),
                )
                if frames_result is None:
                    fallback = True
            if frames_result is None:
                frames_result = _capture_frames_videoshot(
                    client, bvid, int(cid), chosen_page, page_duration, timestamps, dest_dir,
                    fallback_from_ffmpeg=fallback,
                )

        owner = view.get("owner") if isinstance(view.get("owner"), dict) else {}
        url = f"https://www.bilibili.com/video/{bvid}" if bvid else f"https://www.bilibili.com/video/av{aid}"
        if chosen_page > 1:
            url += f"?p={chosen_page}"

        out: dict = {
            "ok": True,
            "action": "watch_video",
            "site": site,
            "video": {
                "bvid": bvid,
                "aid": aid,
                "cid": int(cid),
                "title": view.get("title") or "",
                "author": owner.get("name") or "",
                "author_mid": owner.get("mid"),
                "cover": view.get("pic") or "",
                "desc": view.get("desc") or "",
                "duration": int(page_duration),
                "total_duration": int(view.get("duration") or page_duration),
                "page": chosen_page,
                "page_count": len(pages) or 1,
                "pages": pages,
                "url": url,
            },
            "subtitle": subtitle,
            "frames": frames_result,
        }
        if ref.get("short_link"):
            out["source"] = {
                "short_link": ref["short_link"],
                "resolved_url": ref.get("resolved_url"),
            }
        brief = account_brief(creds)
        if brief:
            out["account"] = brief
        return out
    finally:
        client.close()
