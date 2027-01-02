"""视频投稿：上传视频文件 + 封面 + 元数据提交。

分片上传、线路选择、封面转码、提交稿件交给 bilibili-api-python 的 VideoUploader，
这里负责参数校验、预演（dry-run）和结果整理。
"""

from __future__ import annotations

import re
from pathlib import Path

from .bridge import make_credential, run_lib
from .common import cred_site, done, dry_run, require_creds
from .errors import InputError


def parse_tags(raw: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[,，]", raw or "") if p.strip()]
    seen: list[str] = []
    for p in parts:
        if p not in seen:
            seen.append(p)
    if not seen:
        raise InputError("至少需要 1 个标签（--tags \"标签1,标签2\"）")
    if len(seen) > 10:
        raise InputError(f"标签最多 10 个，当前 {len(seen)} 个")
    for tag in seen:
        if len(tag) > 20:
            raise InputError(f"单个标签最长 20 字，过长：{tag!r}")
    return seen


def _existing_file(value: str, label: str) -> Path:
    if not value:
        raise InputError(f"缺少{label}路径")
    p = Path(value).expanduser().resolve()
    if not p.is_file():
        raise InputError(f"{label}不存在或不是文件：{p}")
    return p


def _parse_tid(value) -> int:
    text = str(value).strip()
    if not text.isdigit() or int(text) <= 0:
        raise InputError(f"分区号 --tid 必须是正整数，收到：{value!r}", hint="例如生活区 160")
    return int(text)


def _inspect_cover(path: Path) -> dict:
    """在预演阶段就确认封面是可读图片，避免真正上传时才发现。"""
    try:
        from PIL import Image

        with Image.open(path) as im:
            fmt = (im.format or "").lower()
            width, height = im.size
            im.verify()
    except Exception as exc:  # noqa: BLE001 - PIL 的异常类型较多，统一转成输入错误
        raise InputError(
            f"封面文件不是有效的图片：{path}（{type(exc).__name__}）",
            hint="请提供 jpg / png / webp 等常见格式的图片文件",
        ) from exc
    return {"format": fmt, "width": width, "height": height}


def upload_video(
    file: str,
    title: str,
    cover: str,
    tid,
    tags: str,
    *,
    desc: str = "",
    page_title: str | None = None,
    reprint_source: str | None = None,
    no_reprint: bool = False,
    yes: bool = False,
    account: str | None = None,
) -> dict:
    creds = require_creds(account)
    site = cred_site(creds)

    file_path = _existing_file(file, "视频文件")
    size = file_path.stat().st_size
    if size <= 0:
        raise InputError(f"视频文件是空文件：{file_path}")
    cover_path = _existing_file(cover, "封面图片")
    cover_image = _inspect_cover(cover_path)

    if not isinstance(title, str) or not title.strip():
        raise InputError("视频标题不能为空（--title）")
    if len(title) > 80:
        raise InputError(f"视频标题最多 80 字，当前 {len(title)} 字")
    if desc is None:
        desc = ""
    if len(desc) > 2000:
        raise InputError(f"视频简介最多 2000 字，当前 {len(desc)} 字")
    tid_int = _parse_tid(tid)
    tag_list = parse_tags(tags)

    p_title = (page_title or title).strip()
    if len(p_title) > 80:
        raise InputError(f"分 P 标题最多 80 字，当前 {len(p_title)} 字")

    original = True
    source = None
    if reprint_source is not None:
        source = reprint_source.strip()
        if not source:
            raise InputError("--reprint-source 不能为空（转载需注明来源）")
        if len(source) > 200:
            raise InputError("转载来源最多 200 字")
        original = False

    summary = (
        f"上传投稿视频《{title}》到分区 {tid_int}：文件 {file_path.name}"
        f"（{_human_size(size)}），封面 {cover_path.name}，标签「{', '.join(tag_list)}」"
    )
    if not original:
        summary += f"，转载来源「{source}」"
    summary += "；提交后进入 B 站审核，审核通过才对外可见"

    preview = {
        "video": {
            "file": str(file_path),
            "size_bytes": size,
            "size_human": _human_size(size),
            "title": title,
            "page_title": p_title,
            "desc": desc,
            "tid": tid_int,
            "tags": tag_list,
            "cover": str(cover_path),
            "cover_image": cover_image,
            "original": original,
            "source": source,
            "no_reprint": bool(no_reprint),
        },
    }
    if not yes:
        return dry_run("upload_video", summary, preview, site=site, account=creds)

    res = run_lib(
        _upload_async(
            creds=creds,
            file_path=file_path,
            page_title=p_title,
            title=title,
            desc=desc,
            cover_path=cover_path,
            tags=tag_list,
            tid=tid_int,
            original=original,
            source=source,
            no_reprint=no_reprint,
        )
    )
    result: dict = {"file": str(file_path), "size_bytes": size}
    if isinstance(res, dict):
        for key in ("bvid", "aid", "title", "code"):
            if key in res and not isinstance(res[key], (dict, list)):
                result[key] = res[key]
    else:
        result["raw"] = str(res)[:300]
    return done("upload_video", summary, result, site=site, account=creds)


def _human_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{n} B"


async def _upload_async(
    *,
    creds: dict,
    file_path: Path,
    page_title: str,
    title: str,
    desc: str,
    cover_path: Path,
    tags: list[str],
    tid: int,
    original: bool,
    source: str | None,
    no_reprint: bool,
):
    from bilibili_api import video_uploader

    credential = make_credential(creds)
    page = video_uploader.VideoUploaderPage(path=str(file_path), title=page_title, description="")
    meta = video_uploader.VideoMeta(
        tid=tid,
        title=title,
        desc=desc,
        cover=str(cover_path),
        tags=tags,
        original=original,
        source=source,
        no_reprint=no_reprint,
    )
    uploader = video_uploader.VideoUploader(pages=[page], meta=meta, credential=credential)
    return await uploader.start()
