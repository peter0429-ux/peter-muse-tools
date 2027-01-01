"""通过本地云引擎下载 MakerWorld 国际站的打印配置。"""
from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

from . import cloud, makerworld_file


class EngineDownloadError(ValueError):
    pass


def _work_dir(cfg: dict) -> Path:
    env = (cfg.get("engine") or {}).get("env") or {}
    value = env.get("BAMBU_WORK_DIR", os.environ.get("BAMBU_WORK_DIR"))
    work = Path.home() / ".bambu-mcp" / "work" if value is None else Path(str(value))
    if not work.is_absolute() or "\0" in str(work):
        raise EngineDownloadError("请把云引擎的 BAMBU_WORK_DIR 设置为绝对路径。")
    work.mkdir(parents=True, exist_ok=True)
    return work.resolve()


def _failure(message: str) -> EngineDownloadError:
    # 错误正文可能包含下载地址或账号信息，只返回已知类别对应的提示。
    if "No MakerWorld token" in message or "HTTP 401" in message:
        return EngineDownloadError("MakerWorld 授权缺失或已过期，请在云引擎目录运行 npm run login 后重试。")
    if "HTTP 429" in message:
        return EngineDownloadError("MakerWorld 下载请求过于频繁，请稍后重试。")
    if "MakerWorld refused the download" in message or "HTTP 403" in message:
        return EngineDownloadError("MakerWorld 拒绝下载，请检查国际站账号的下载权限和打印配置是否可用。")
    if "Download failed" in message or "超时" in message:
        return EngineDownloadError("MakerWorld 下载失败，请检查网络和打印配置后重试。")
    return EngineDownloadError("云引擎未完成下载，请确认已启用支持 makerworld_download 的云引擎。")


def _request(cfg: dict, instance_id: int, folder: Path) -> str:
    try:
        raw = cloud.Engine(cfg).call("makerworld_download", {"instance_id": instance_id, "out_dir": str(folder)})
    except (cloud.EngineError, OSError, TypeError, ValueError) as exc:
        raise _failure(str(exc)) from None
    try:
        result = cloud.normalize_call(raw)
    except (AttributeError, TypeError):
        raise EngineDownloadError("云引擎返回的下载回执格式无效。") from None
    # 下游也会用 isError=false 的普通文本报告授权或下载失败。
    text = result["text"].strip()
    if not result["ok"] or not text.startswith("Downloaded "):
        raise _failure(text)
    return text


def _confirmed_file(folder: Path, receipt: str) -> tuple[Path, os.stat_result]:
    # 只从本次独立目录挑选文件，绝不按回执里的外部路径直接打开。
    entries = list(folder.iterdir())
    if len(entries) != 1 or entries[0].suffix.lower() != ".3mf":
        raise EngineDownloadError("本次下载目录应只包含一个 3MF 文件。")
    path = entries[0]
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise EngineDownloadError("云引擎未生成独立的常规 3MF 文件。")
    # 上游按 Math.round(bytes / 1024) 显示整数 KB，恰好半 KB 时向上取整。
    if receipt != f"Downloaded {path} ({(info.st_size + 512) // 1024} KB).":
        raise EngineDownloadError("云引擎下载回执与实际文件不一致，请重试。")
    return path, info


def download(cfg: dict, *, design_id: int, instance_id: int, max_bytes: int) -> dict:
    """获取并校验独立下载目录里的 3MF，返回本地保存结果。"""
    try:
        with tempfile.TemporaryDirectory(prefix="makerworld-", dir=_work_dir(cfg)) as tmp:
            folder = Path(tmp)
            receipt = _request(cfg, instance_id, folder)
            path, info = _confirmed_file(folder, receipt)
            with path.open("rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    raise EngineDownloadError("下载文件已变更，请重试。")
                return makerworld_file.save_model(stream, source="global", design_id=design_id,
                                                  instance_id=instance_id, max_bytes=max_bytes,
                                                  expected_size=info.st_size)
    except OSError:
        raise EngineDownloadError("无法读写 MakerWorld 下载目录，请检查目录权限和磁盘空间。") from None
