"""MakerWorld 3MF 入库。只检查并保留原文件，不解包到磁盘或执行内含指令。"""
from __future__ import annotations

import hashlib
import stat
import tempfile
import threading
import zipfile
import zlib
from pathlib import Path
from typing import BinaryIO
from xml.parsers import expat

from . import config as C

_BLOCK = 256 * 1024
_MAX_ENTRIES = 10_000
_MAX_EXPANDED = 2 * 1024**3
_PUBLISH_LOCK = threading.Lock()


class ModelError(ValueError):
    pass


def _reject_doctype(*_args) -> None:
    raise ModelError("3MF 模型不允许使用 XML 文档类型声明")


def _check_part(stream: BinaryIO, is_model: bool) -> bool:
    """读到 EOF 触发 ZIP 的 CRC 校验。XML 逐块解析，不创建顶点和三角形树。"""
    found = False
    if is_model:
        parser = expat.ParserCreate(namespace_separator="}")
        parser.StartDoctypeDeclHandler = _reject_doctype

        def check_content(name, _attrs):
            nonlocal found
            if name.rsplit("}", 1)[-1] in {"mesh", "vertex", "component"}:
                found = True
                # 后续大量顶点交给 Expat 检查 XML 完整性，无需再回调 Python。
                parser.StartElementHandler = None

        def check_root(name, _attrs):
            if name.rsplit("}", 1)[-1] != "model":
                raise ModelError("3MF 模型 XML 根节点无效")
            parser.StartElementHandler = check_content

        parser.StartElementHandler = check_root
    while block := stream.read(_BLOCK):
        if is_model:
            parser.Parse(block, False)
    if is_model:
        parser.Parse(b"", True)
    return found


def _check_members(archive: zipfile.ZipFile) -> None:
    entries = archive.infolist()
    if len(entries) > _MAX_ENTRIES or sum(x.file_size for x in entries) > _MAX_EXPANDED:
        raise ModelError("3MF 文件数量或展开大小超过限制（1 万项、2 GiB）")
    seen = set()
    found = False
    for entry in entries:
        name = entry.filename.casefold()
        if (entry.orig_filename != entry.filename or name.startswith("/") or "\\" in name
                or ":" in name or ".." in name.split("/") or name in seen
                or stat.S_ISLNK(entry.external_attr >> 16)):
            raise ModelError("3MF 压缩包包含无效或重复的路径")
        seen.add(name)
        if entry.flag_bits & 1 or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ModelError("3MF 压缩包已加密或使用了不支持的压缩方式")
        # 主文件可只引用 3D/Objects/ 下的组件，逐个检查所有模型分件。
        is_model = name.startswith("3d/") and name.endswith(".model")
        with archive.open(entry) as part:
            if _check_part(part, is_model):
                found = True
    if not found:
        raise ModelError("3MF 中没有可识别的 3D 模型或组件")


def _validate(path: Path) -> None:
    try:
        with path.open("rb") as file:
            if file.read(4) != b"PK\x03\x04":
                raise ModelError("未收到 3MF 文件，请检查 MakerWorld 下载权限或登录状态")
            with zipfile.ZipFile(file) as archive:
                _check_members(archive)
    except ModelError:
        raise
    except (zipfile.BadZipFile, zlib.error, expat.ExpatError, EOFError, ValueError,
            LookupError, NotImplementedError) as exc:
        raise ModelError("3MF 压缩包或模型数据损坏，请重新下载") from exc


def _publish(path: Path, target: Path, sha256: str) -> None:
    try:
        with _PUBLISH_LOCK:
            path.replace(target)
    except PermissionError:
        # Windows 上并行下载或切片可能占用同名文件。只在核对内容后复用。
        if target.is_symlink() or not target.is_file():
            raise
        existing = hashlib.sha256()
        with target.open("rb") as file:
            while block := file.read(_BLOCK):
                existing.update(block)
        if existing.hexdigest() != sha256:
            raise


def save_model(stream: BinaryIO, *, source: str, design_id: int, instance_id: int,
               max_bytes: int, expected_size: int | None = None) -> dict:
    """从调用方持有的流读取模型。内容校验成功后，在同目录原子发布。"""
    if source not in ("cn", "global") or any(type(n) is not int or n <= 0 for n in (design_id, instance_id)):
        raise ModelError("MakerWorld 站点或模型、配置 ID 无效")
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ModelError("下载大小上限无效")
    if expected_size is not None:
        if type(expected_size) is not int or expected_size <= 0:
            raise ModelError("下载文件为空或长度无效")
        if expected_size > max_bytes:
            raise ModelError(f"下载文件超过大小限制（{max_bytes} 字节）")

    directory = (C.data_dir() / "uploads" / "makerworld").absolute()
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    limit = expected_size or max_bytes
    tmp = tempfile.NamedTemporaryFile(dir=directory, suffix=".part", delete=False)
    path = Path(tmp.name)
    try:
        with tmp:
            while block := stream.read(min(_BLOCK, limit - size + 1)):
                size += len(block)
                if size > max_bytes:
                    raise ModelError(f"下载文件超过大小限制（{max_bytes} 字节）")
                if size > limit:
                    raise ModelError("下载文件大于声明的长度")
                digest.update(block)
                tmp.write(block)
        if not size:
            raise ModelError("下载文件为空")
        if expected_size is not None and size != expected_size:
            raise ModelError("下载文件长度不足，请重新下载")
        _validate(path)
        sha256 = digest.hexdigest()
        target = directory / f"mw-{source}-{design_id}-{instance_id}-{sha256}.3mf"
        _publish(path, target, sha256)
        return {"path": str(target), "model_path": str(target), "bytes": size, "sha256": sha256}
    finally:
        path.unlink(missing_ok=True)
