#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""muse-icloud: 直接操作 iCloud Drive 的命令行工具（JSON 输出，供 Muse 调用）。

不经过浏览器，底层通过 pyicloud 调用 iCloud Drive 私有 Web API。
完整用法见同目录 README.md 与 SKILL.md。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TOOL_NAME = "muse-icloud"
TOOL_VERSION = "1.0.0"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NEED_2FA = 2
EXIT_USAGE = 2
EXIT_CONFIRM = 3


# ---------------------------------------------------------------------------
# 错误与输出
# ---------------------------------------------------------------------------


class ToolError(Exception):
    """结构化错误，最终以 JSON 输出到 stdout。"""

    def __init__(
        self,
        code: str,
        message: str,
        detail: Any = None,
        exit_code: int = EXIT_ERROR,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail
        self.exit_code = exit_code


class JsonArgumentParser(argparse.ArgumentParser):
    """argparse 的错误也转成 JSON，保证 stdout 永远是 JSON。"""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise ToolError("USAGE", message, exit_code=EXIT_USAGE)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return _iso(obj)
    if isinstance(obj, (set, frozenset, tuple)):
        return list(obj)
    if isinstance(obj, Path):
        return str(obj)
    return str(obj)


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(
        json.dumps(payload, ensure_ascii=False, default=_json_default) + "\n"
    )
    sys.stdout.flush()


def _emit_ok(data: Any) -> int:
    _emit({"ok": True, "tool": TOOL_NAME, "version": TOOL_VERSION, "data": data})
    return EXIT_OK


def _emit_error(err: ToolError) -> int:
    error: dict[str, Any] = {"code": err.code, "message": err.message}
    if err.detail is not None:
        error["detail"] = err.detail
    _emit({"ok": False, "tool": TOOL_NAME, "version": TOOL_VERSION, "error": error})
    return err.exit_code


def _utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 配置 / 凭据
# ---------------------------------------------------------------------------


def app_home() -> Path:
    override = os.environ.get("MUSE_ICLOUD_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "muse-icloud"


def config_path() -> Path:
    return app_home() / "config.json"


def cookie_dir() -> Path:
    return app_home() / "cookies"


def load_config() -> dict[str, Any]:
    path = config_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_config(cfg: dict[str, Any]) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("config.json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def remember_account(cfg: dict[str, Any], email: str, region: str) -> None:
    if cfg.get("email") != email or cfg.get("region") != region:
        cfg["email"] = email
        cfg["region"] = region
        save_config(cfg)


def resolve_email(args: Any, cfg: dict[str, Any]) -> str:
    email = (
        getattr(args, "email", None)
        or os.environ.get("ICLOUD_EMAIL", "").strip()
        or str(cfg.get("email") or "").strip()
    )
    if not email:
        raise ToolError(
            "NO_ACCOUNT",
            "未配置 Apple ID：请设置环境变量 ICLOUD_EMAIL，或运行 "
            "muse-icloud auth login --email <你的 Apple ID>",
        )
    return str(email).strip()


def resolve_password(cfg: dict[str, Any], *, allow_prompt: bool = False) -> str:
    pw = os.environ.get("ICLOUD_PASSWORD", "")
    if pw:
        return pw
    saved = cfg.get("password")
    if saved:
        return str(saved)
    if allow_prompt and sys.stdin.isatty():
        import getpass

        pw = getpass.getpass("Apple ID password (App-specific password recommended): ")
        if pw:
            return pw
    raise ToolError(
        "NO_PASSWORD",
        "缺少密码：请设置环境变量 ICLOUD_PASSWORD（推荐用 Apple App 专用密码，"
        "在 appleid.apple.com 生成），或运行 auth login --save-password 保存。",
    )


def resolve_region_pref(args: Any, cfg: dict[str, Any]) -> str:
    region = getattr(args, "region", None)
    if not region:
        region = os.environ.get("ICLOUD_REGION", "").strip().lower() or None
    if not region and os.environ.get("ICLOUD_CHINA", "") == "1":
        region = "cn"
    if not region:
        region = str(cfg.get("region") or "auto").lower()
    return region if region in ("auto", "cn", "global") else "auto"


# ---------------------------------------------------------------------------
# 连接 iCloud
# ---------------------------------------------------------------------------


def _import_pyicloud():
    try:
        from pyicloud import PyiCloudService
        from pyicloud import exceptions as px
    except Exception as exc:  # pragma: no cover - 依赖缺失时给出明确指引
        raise ToolError(
            "DEPENDENCY_MISSING",
            "未安装 pyicloud 依赖。请重新运行 install.sh（它会创建 venv 并安装 pyicloud）。",
            detail=str(exc),
        ) from exc
    return PyiCloudService, px


def connect(email: str, password: str, region_pref: str):
    """登录并返回 (api, region_used)，region_used 为 'cn' 或 'global'。"""
    PyiCloudService, px = _import_pyicloud()
    candidates = {"cn": [True], "global": [False], "auto": [False, True]}[region_pref]
    last_error: Exception | None = None

    for china in candidates:
        try:
            api = PyiCloudService(
                apple_id=email,
                password=password,
                china_mainland=china,
                cookie_directory=str(cookie_dir()),
            )
        except px.PyiCloudAcceptTermsException as exc:
            raise ToolError(
                "TERMS_REQUIRED",
                "Apple 要求先同意条款（请在 appleid.apple.com 或 icloud.com 网页确认后重试）。",
                detail=str(exc),
            ) from exc
        except px.PyiCloudAccountLockedException as exc:
            raise ToolError(
                "ACCOUNT_LOCKED",
                "Apple ID 已被锁定，请先在 Apple 官方渠道解锁。",
                detail=str(exc),
            ) from exc
        except px.PyiCloudConnectionException as exc:
            raise ToolError("NETWORK", f"无法连接 iCloud：{exc}") from exc
        except px.PyiCloudFailedLoginException as exc:
            last_error = exc
            continue
        except px.PyiCloudException as exc:
            last_error = exc
            continue
        return api, ("cn" if china else "global")

    tried = "（已尝试国际区与中国区）" if len(candidates) > 1 else ""
    raise ToolError(
        "AUTH_FAILED",
        "登录失败：请检查 Apple ID、密码或 App 专用密码是否正确" + tried,
        detail=str(last_error) if last_error else None,
    )


def _needs_2fa(api: Any) -> bool:
    try:
        return bool(getattr(api, "requires_2fa", False))
    except Exception:
        return False


def require_api(args: Any):
    cfg = load_config()
    email = resolve_email(args, cfg)
    password = resolve_password(cfg)
    region_pref = resolve_region_pref(args, cfg)
    api, region = connect(email, password, region_pref)
    remember_account(cfg, email, region)
    if _needs_2fa(api):
        raise ToolError(
            "NEED_2FA",
            "此 Apple ID 需要两步验证。先运行 muse-icloud auth login --email <email> "
            "触发验证码（会发到你的 Apple 可信设备），再带 --code <6位验证码> 重试。",
            detail={"email": email, "region": region},
            exit_code=EXIT_NEED_2FA,
        )
    return api


# ---------------------------------------------------------------------------
# iCloud Drive 路径与节点工具
# ---------------------------------------------------------------------------


def norm_remote(path: str) -> str:
    if path is None:
        return "/"
    raw = str(path).strip()
    if "\x00" in raw:
        raise ToolError("INVALID_PATH", "路径包含非法字符")
    raw = raw.replace("\\", "/")
    if not raw.startswith("/"):
        raw = "/" + raw
    parts = [x for x in raw.split("/") if x not in ("", ".")]
    if any(x == ".." for x in parts):
        raise ToolError("INVALID_PATH", f"路径不能包含 '..'：{path}")
    return "/" + "/".join(parts)


def _split(path: str) -> tuple[str, str]:
    path = norm_remote(path)
    if path == "/":
        return "/", ""
    parent, name = path.rsplit("/", 1)
    return (parent or "/"), name


def _join(base: str, name: str) -> str:
    base = norm_remote(base)
    name = str(name)
    if not name:
        return base
    return ("/" + name) if base == "/" else f"{base}/{name}"


def _dirname(path: str) -> str:
    return _split(path)[0]


def _basename(path: str) -> str:
    return _split(path)[1]


def _kind(node: Any) -> str:
    try:
        node_type = str(getattr(node, "type", "") or "").lower()
    except Exception:
        node_type = ""
    return "file" if node_type == "file" else "folder"


def _children_list(node: Any, *, force: bool = True) -> list[Any]:
    try:
        return list(node.get_children(force=force))
    except KeyError:
        # 空文件夹 / 尚未下发的 items
        return []


def _child(node: Any, name: str, *, force: bool = True) -> Any | None:
    for child in _children_list(node, force=force):
        if child.name == name:
            return child
    return None


def _resolve(api: Any, path: str) -> Any:
    path = norm_remote(path)
    node = api.drive.root
    if path == "/":
        return node
    for part in path.strip("/").split("/"):
        if _kind(node) != "folder":
            raise ToolError(
                "NOT_FOUND", f"iCloud Drive 中不存在：{path}", detail={"path": path}
            )
        found = _child(node, part, force=True)
        if found is None:
            raise ToolError(
                "NOT_FOUND",
                f"iCloud Drive 中不存在：{path}",
                detail={"path": path, "missing": part},
            )
        node = found
    return node


def _try_resolve(api: Any, path: str) -> Any | None:
    try:
        return _resolve(api, path)
    except ToolError as err:
        if err.code == "NOT_FOUND":
            return None
        raise


def _iso(dt: Any) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(dt)


def _node_info(node: Any, path: str | None = None) -> dict[str, Any]:
    try:
        size = node.size
    except Exception:
        size = None
    info: dict[str, Any] = {
        "name": node.name,
        "type": _kind(node),
        "size": int(size) if size is not None else None,
        "date_modified": _iso(getattr(node, "date_modified", None)),
        "id": node.data.get("docwsid") or node.data.get("drivewsid"),
    }
    if path is not None:
        info["path"] = path
    return info


def _ensure_dir(api: Any, path: str) -> Any:
    """逐级确保文件夹存在（类似 mkdir -p），返回最终节点。"""
    path = norm_remote(path)
    node = api.drive.root
    if path == "/":
        return node
    current = "/"
    for part in path.strip("/").split("/"):
        existing = _child(node, part, force=True)
        if existing is not None:
            current = _join(current, part)
            if _kind(existing) != "folder":
                raise ToolError(
                    "NOT_A_DIR", f"路径中存在同名文件而非文件夹：{current}"
                )
            node = existing
            continue
        node.mkdir(part)
        current = _join(current, part)
        node = _resolve(api, current)
    return node


# ---------------------------------------------------------------------------
# auth 命令
# ---------------------------------------------------------------------------


def cmd_auth_login(args: Any) -> dict[str, Any]:
    cfg = load_config()
    email = resolve_email(args, cfg)
    password = resolve_password(cfg, allow_prompt=True)
    region_pref = resolve_region_pref(args, cfg)

    api, region = connect(email, password, region_pref)
    remember_account(cfg, email, region)
    if getattr(args, "save_password", False):
        cfg["password"] = password
        save_config(cfg)

    two_factor_used = False
    if _needs_2fa(api):
        two_factor_used = True
        code = args.code
        if code is None and getattr(args, "wait_code", False):
            try:
                code = sys.stdin.readline().strip() or None
            except Exception:
                code = None
        if code is None:
            delivery = "unknown"
            try:
                api.request_2fa_code()
                delivery = str(getattr(api, "two_factor_delivery_method", "") or "unknown")
            except Exception as exc:
                raise ToolError(
                    "NEED_2FA",
                    "需要两步验证，但请求验证码失败：" + str(exc),
                    detail={"email": email, "region": region},
                    exit_code=EXIT_NEED_2FA,
                ) from exc
            notice = getattr(api, "two_factor_delivery_notice", None)
            raise ToolError(
                "NEED_2FA",
                "需要两步验证：验证码已发往你的 Apple 可信设备/手机。拿到 6 位验证码后运行："
                " muse-icloud auth login --email <email> --code <验证码>",
                detail={
                    "email": email,
                    "region": region,
                    "delivery": delivery,
                    "notice": str(notice) if notice else None,
                },
                exit_code=EXIT_NEED_2FA,
            )
        try:
            valid = bool(api.validate_2fa_code(str(code).strip()))
        except Exception as exc:
            raise ToolError(
                "INVALID_2FA_CODE",
                "验证码校验失败（可能已过期或被使用）。请重新运行不带 --code 的 "
                "auth login 触发新验证码后立刻重试。",
                detail=str(exc),
                exit_code=EXIT_NEED_2FA,
            ) from exc
        if not valid:
            raise ToolError(
                "INVALID_2FA_CODE",
                "验证码不正确。请重新运行不带 --code 的 auth login 触发新验证码后重试。",
                exit_code=EXIT_NEED_2FA,
            )
        try:
            api.trust_session()
        except Exception:
            pass

    try:
        _ = api.drive.root
        drive_ok = True
    except Exception as exc:
        raise ToolError(
            "DRIVE_UNAVAILABLE", f"登录成功但无法访问 iCloud Drive：{exc}"
        ) from exc

    return {
        "email": email,
        "region": region,
        "two_factor_used": two_factor_used,
        "trusted": bool(getattr(api, "is_trusted_session", False)),
        "drive": drive_ok,
        "saved_password": bool(cfg.get("password")),
    }


def cmd_auth_status(args: Any) -> dict[str, Any]:
    cfg = load_config()
    info: dict[str, Any] = {
        "home": str(app_home()),
        "config_file": str(config_path()),
        "has_saved_password": bool(cfg.get("password")),
        "configured": False,
        "authenticated": False,
        "needs_2fa": False,
        "email": None,
        "region": cfg.get("region"),
    }
    try:
        email = resolve_email(args, cfg)
    except ToolError:
        return info
    info["configured"] = True
    info["email"] = email

    try:
        password = resolve_password(cfg)
    except ToolError:
        info["error"] = "NO_PASSWORD"
        return info

    api, region = connect(email, password, resolve_region_pref(args, cfg))
    remember_account(cfg, email, region)
    needs_2fa = _needs_2fa(api)
    info.update(
        {
            "region": region,
            "authenticated": not needs_2fa,
            "needs_2fa": needs_2fa,
            "trusted": bool(getattr(api, "is_trusted_session", False)),
        }
    )
    if needs_2fa:
        info["error"] = "NEED_2FA"
    return info


def cmd_auth_logout(args: Any) -> dict[str, Any]:
    cfg = load_config()
    removed: list[str] = []
    cookies = cookie_dir()
    if cookies.exists():
        shutil.rmtree(cookies, ignore_errors=True)
        removed.append(str(cookies))
    if "password" in cfg:
        cfg.pop("password", None)
        save_config(cfg)
        removed.append("saved_password")
    return {
        "removed": removed,
        "note": "已清除本地 iCloud 会话（email / region 配置保留）。",
    }


# ---------------------------------------------------------------------------
# 查询类命令
# ---------------------------------------------------------------------------


def cmd_status(args: Any) -> dict[str, Any]:
    return cmd_auth_status(args)


def cmd_quota(args: Any) -> dict[str, Any]:
    api = require_api(args)
    try:
        usage = api.account.storage.usage
        used = int(usage.used_storage_in_bytes)
        total = int(usage.total_storage_in_bytes)
    except Exception as exc:
        raise ToolError("UPSTREAM_ERROR", f"获取 iCloud 存储配额失败：{exc}") from exc
    return {
        "used_bytes": used,
        "total_bytes": total,
        "available_bytes": max(total - used, 0),
        "used_percent": round(used * 100.0 / total, 2) if total else None,
    }


def cmd_ls(args: Any) -> dict[str, Any]:
    api = require_api(args)
    path = norm_remote(args.path or "/")
    node = _resolve(api, path)
    if _kind(node) == "file":
        return {
            "path": path,
            "type": "file",
            "count": 1,
            "entries": [_node_info(node, path)],
        }
    entries = [
        _node_info(child, _join(path, child.name))
        for child in _children_list(node, force=True)
    ]
    entries.sort(key=lambda e: (0 if e["type"] == "folder" else 1, str(e["name"]).lower()))
    return {"path": path, "type": "folder", "count": len(entries), "entries": entries}


def cmd_stat(args: Any) -> dict[str, Any]:
    api = require_api(args)
    path = norm_remote(args.path)
    node = _resolve(api, path)
    info = _node_info(node, path)
    if _kind(node) == "folder":
        info["children_count"] = len(_children_list(node, force=False))
    return info


def cmd_search(args: Any) -> dict[str, Any]:
    api = require_api(args)
    root_path = norm_remote(args.path or "/")
    root = _resolve(api, root_path)
    query = str(args.query)
    needle = query if args.case_sensitive else query.lower()
    limit = max(1, int(args.limit))
    max_depth = max(0, int(args.max_depth))

    results: list[dict[str, Any]] = []
    truncated = False
    visited = 0
    queue: deque[tuple[Any, str, int]] = deque([(root, root_path, 0)])
    while queue and not truncated:
        node, path, depth = queue.popleft()
        for child in _children_list(node, force=False):
            visited += 1
            child_path = _join(path, child.name)
            haystack = child.name if args.case_sensitive else child.name.lower()
            if needle in haystack:
                results.append(_node_info(child, child_path))
                if len(results) >= limit:
                    truncated = True
                    break
            if _kind(child) == "folder" and depth < max_depth:
                queue.append((child, child_path, depth + 1))
    return {
        "query": query,
        "root": root_path,
        "count": len(results),
        "truncated": truncated,
        "visited": visited,
        "results": results,
    }


# ---------------------------------------------------------------------------
# 写入类命令
# ---------------------------------------------------------------------------


class _NamedFile:
    """给文件对象一个只含 basename 的 .name，pyicloud 上传时用它当远程文件名。"""

    def __init__(self, fh: Any, name: str) -> None:
        self._fh = fh
        self.name = name

    def __getattr__(self, item: str) -> Any:
        return getattr(self._fh, item)


def _upload_one(
    api: Any,
    local_file: Path,
    parent_path: str,
    parent_node: Any,
    target_name: str,
    overwrite: bool,
) -> dict[str, Any]:
    target_path = _join(parent_path, target_name)
    existing = _child(parent_node, target_name, force=True)
    if existing is not None:
        if not overwrite:
            raise ToolError(
                "EXISTS",
                f"目标已存在：{target_path}（加 --overwrite 覆盖；旧文件会移入“最近删除”）",
                detail={"path": target_path},
            )
        try:
            existing.move_to_trash()
        except Exception as exc:
            raise ToolError(
                "UPSTREAM_ERROR", f"无法移除已存在的目标 {target_path}：{exc}"
            ) from exc

    size_in = local_file.stat().st_size
    try:
        with open(local_file, "rb") as fh:
            data = fh.read()
            import io
            buf = io.BytesIO(data)
            buf.name = target_name
            parent_node.upload(buf)
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(
            "UPLOAD_FAILED", f"上传失败 {local_file} -> {target_path}：{exc}"
        ) from exc

    size_out: int | None = None
    try:
        fresh = _resolve(api, target_path)
        size_out = int(fresh.size) if fresh.size is not None else None
    except ToolError:
        pass
    if size_out is not None and size_out != size_in:
        raise ToolError(
            "SIZE_MISMATCH",
            f"上传后校验不一致：本地 {size_in} 字节，iCloud 显示 {size_out} 字节。"
            " 文件可能已部分写入，请用 ls 检查。",
            detail={"local": str(local_file), "remote": target_path},
        )
    return {
        "local": str(local_file.resolve()),
        "remote": target_path,
        "bytes": size_in,
        "remote_size": size_out,
    }


def _plan_upload(
    api: Any, remote: str, local_name: str, name_override: str | None
) -> tuple[str, Any, str]:
    """决定上传的父目录与目标文件名。

    规则：
    - remote 指向已存在的文件夹 → 目标 = <remote>/<name_override 或 本地文件名>
    - remote 指向已存在的文件   → 目标 = remote 本身（需要 --overwrite）
    - remote 不存在             → 把 remote 当作目标文件路径，父目录必须存在
    """
    existing = _try_resolve(api, remote)
    if existing is not None and _kind(existing) == "folder":
        return remote, existing, (name_override or local_name)
    if existing is not None:
        parent_path = _dirname(remote)
        parent = _resolve(api, parent_path)
        if _kind(parent) != "folder":
            raise ToolError("NOT_A_DIR", f"父级不是文件夹：{parent_path}")
        return parent_path, parent, (name_override or _basename(remote))
    parent_path = _dirname(remote)
    parent = _resolve(api, parent_path)
    if _kind(parent) != "folder":
        raise ToolError("NOT_A_DIR", f"父级不是文件夹：{parent_path}")
    return parent_path, parent, (name_override or _basename(remote) or local_name)


def _upload_dir(
    api: Any, local_dir: Path, remote_dir: str, overwrite: bool
) -> dict[str, Any]:
    remote_dir = norm_remote(remote_dir)
    _ensure_dir(api, remote_dir)
    uploaded: list[dict[str, Any]] = []
    bytes_total = 0
    for root, dirs, files in os.walk(local_dir):
        dirs.sort()
        files.sort()
        rel = os.path.relpath(root, local_dir)
        rdir = remote_dir if rel == "." else _join(remote_dir, rel.replace(os.sep, "/"))
        _ensure_dir(api, rdir)
        for filename in files:
            src = Path(root) / filename
            parent = _resolve(api, rdir)
            info = _upload_one(api, src, rdir, parent, filename, overwrite)
            uploaded.append(
                {"local": info["local"], "remote": info["remote"], "bytes": info["bytes"]}
            )
            bytes_total += info["bytes"]
    return {
        "remote_root": remote_dir,
        "count": len(uploaded),
        "bytes_total": bytes_total,
        "uploaded": uploaded,
    }


def cmd_upload(args: Any) -> dict[str, Any]:
    api = require_api(args)
    local = Path(args.local).expanduser()
    if not local.exists():
        raise ToolError("LOCAL_NOT_FOUND", f"本地路径不存在：{local}")
    remote = norm_remote(args.remote)
    name_override: str | None = None
    if args.name:
        name_override = str(args.name).strip()
        if (
            not name_override
            or "/" in name_override
            or "\\" in name_override
            or name_override in (".", "..")
        ):
            raise ToolError("INVALID_NAME", f"非法文件名：{args.name}")
    if local.is_dir():
        if not args.recursive:
            raise ToolError(
                "IS_DIR", "本地是文件夹，需要加 --recursive 才会递归上传", detail={"path": str(local)}
            )
        if name_override:
            raise ToolError("INVALID_ARGS", "--name 只能用于单个文件")
        return _upload_dir(api, local, remote, bool(args.overwrite))
    if not local.is_file():
        raise ToolError("LOCAL_NOT_FILE", f"不是普通文件：{local}")
    parent_path, parent, target_name = _plan_upload(
        api, remote, local.name, name_override
    )
    return _upload_one(api, local, parent_path, parent, target_name, bool(args.overwrite))


def _download_file(
    api: Any, remote: str, node: Any, local_arg: str, force: bool
) -> dict[str, Any]:
    local = Path(str(local_arg)).expanduser()
    if local.is_dir() or str(local_arg).endswith(("/", "\\")):
        local.mkdir(parents=True, exist_ok=True)
        dest = local / node.name
    else:
        dest = local
    if dest.exists():
        if dest.is_dir():
            raise ToolError("IS_DIR_LOCAL", f"本地目标是文件夹：{dest}")
        if not force:
            raise ToolError(
                "EXISTS_LOCAL",
                f"本地已存在：{dest}（加 --force 覆盖）",
                detail={"path": str(dest)},
            )
    dest.parent.mkdir(parents=True, exist_ok=True)
    expected: int | None = None
    try:
        expected = int(node.size) if node.size is not None else None
    except Exception:
        expected = None

    tmp = dest.with_name(dest.name + ".muse-icloud-part")
    written = 0
    try:
        if expected == 0:
            with open(tmp, "wb"):
                pass
        else:
            resp = node.open(stream=True)
            status = int(getattr(resp, "status_code", 0) or 0)
            if status != 200:
                raise ToolError(
                    "UPSTREAM_ERROR",
                    f"下载失败：iCloud 返回 HTTP {status}",
                    detail={"remote": remote},
                )
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        fh.write(chunk)
                        written += len(chunk)
            if expected is not None and written != expected:
                raise ToolError(
                    "SIZE_MISMATCH",
                    f"下载不完整：iCloud 显示 {expected} 字节，实际收到 {written} 字节",
                    detail={"remote": remote},
                )
        os.replace(tmp, dest)
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(
            "DOWNLOAD_FAILED", f"下载失败 {remote} -> {dest}：{exc}"
        ) from exc
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return {
        "remote": remote,
        "local": str(dest.resolve()),
        "bytes": written,
        "size": expected,
    }


def _download_dir(
    api: Any, remote_dir: str, node: Any, target_dir: Path, force: bool
) -> dict[str, Any]:
    target_dir = target_dir.expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[dict[str, Any]] = []
    bytes_total = 0
    queue: deque[tuple[Any, str, Path]] = deque([(node, remote_dir, target_dir)])
    while queue:
        cur_node, cur_remote, cur_local = queue.popleft()
        cur_local.mkdir(parents=True, exist_ok=True)
        for child in _children_list(cur_node, force=False):
            child_remote = _join(cur_remote, child.name)
            if _kind(child) == "folder":
                queue.append((child, child_remote, cur_local / child.name))
            else:
                info = _download_file(
                    api, child_remote, child, str(cur_local / child.name), force
                )
                downloaded.append(
                    {
                        "remote": child_remote,
                        "local": info["local"],
                        "bytes": info["bytes"],
                    }
                )
                bytes_total += info["bytes"]
    return {
        "remote_root": remote_dir,
        "local_root": str(target_dir.resolve()),
        "count": len(downloaded),
        "bytes_total": bytes_total,
        "downloaded": downloaded,
    }


def cmd_download(args: Any) -> dict[str, Any]:
    api = require_api(args)
    remote = norm_remote(args.remote)
    node = _resolve(api, remote)
    if _kind(node) == "folder":
        if not args.recursive:
            raise ToolError(
                "IS_DIR", "远程是文件夹，需要加 --recursive 才会递归下载"
            )
        return _download_dir(api, remote, node, Path(args.local), bool(args.force))
    return _download_file(api, remote, node, args.local, bool(args.force))


def cmd_mkdir(args: Any) -> dict[str, Any]:
    api = require_api(args)
    path = norm_remote(args.path)
    if path == "/":
        raise ToolError("INVALID_PATH", "根目录已存在")
    existing = _try_resolve(api, path)
    if existing is not None:
        if args.parents:
            if _kind(existing) != "folder":
                raise ToolError("EXISTS", f"同名文件已存在：{path}")
            return {
                "path": path,
                "created": False,
                "already_existed": True,
                "node": _node_info(existing, path),
            }
        raise ToolError("EXISTS", f"已存在：{path}", detail={"path": path})
    if args.parents:
        _ensure_dir(api, path)
        node = _resolve(api, path)
        return {
            "path": path,
            "created": True,
            "already_existed": False,
            "node": _node_info(node, path),
        }
    parent_path, name = _split(path)
    parent = _resolve(api, parent_path)
    if _kind(parent) != "folder":
        raise ToolError("NOT_A_DIR", f"父级不是文件夹：{parent_path}")
    try:
        parent.mkdir(name)
    except Exception as exc:
        raise ToolError("MKDIR_FAILED", f"创建文件夹失败 {path}：{exc}") from exc
    node = _resolve(api, path)
    return {
        "path": path,
        "created": True,
        "already_existed": False,
        "node": _node_info(node, path),
    }


def cmd_mv(args: Any) -> dict[str, Any]:
    api = require_api(args)
    src_path = norm_remote(args.src)
    dst_path = norm_remote(args.dst)
    if src_path == "/":
        raise ToolError("INVALID_PATH", "不能移动根目录")
    src = _resolve(api, src_path)
    if src_path == dst_path:
        return {
            "moved": False,
            "same": True,
            "path": src_path,
            "node": _node_info(src, src_path),
        }

    dst_existing = _try_resolve(api, dst_path)
    src_parent_path, src_name = _split(src_path)
    if dst_existing is not None and _kind(dst_existing) == "folder":
        dst_parent_path = dst_path
        dst_parent = dst_existing
        target_name = src_name
    elif dst_existing is not None:
        raise ToolError("EXISTS", f"目标已存在：{dst_path}", detail={"path": dst_path})
    else:
        dst_parent_path, target_name = _split(dst_path)
        dst_parent = _resolve(api, dst_parent_path)
        if _kind(dst_parent) != "folder":
            raise ToolError("NOT_A_DIR", f"目标父级不是文件夹：{dst_parent_path}")
    if not target_name or target_name in (".", ".."):
        raise ToolError("INVALID_PATH", f"无效的目标：{args.dst}")
    final_path = _join(dst_parent_path, target_name)
    if final_path == src_path:
        return {
            "moved": False,
            "same": True,
            "path": src_path,
            "node": _node_info(src, src_path),
        }
    if _child(dst_parent, target_name, force=True) is not None:
        raise ToolError("EXISTS", f"目标已存在：{final_path}", detail={"path": final_path})

    cur = src
    try:
        if target_name != src_name:
            cur.rename(target_name)
        if dst_parent_path != src_parent_path:
            cur = _resolve(api, _join(src_parent_path, target_name))
            api.drive.move_nodes_to_node([cur], dst_parent)
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(
            "MOVE_FAILED", f"移动/重命名失败 {src_path} -> {final_path}：{exc}"
        ) from exc

    final_node = _resolve(api, final_path)
    return {
        "moved": True,
        "from": src_path,
        "to": final_path,
        "node": _node_info(final_node, final_path),
    }


def cmd_rm(args: Any) -> dict[str, Any]:
    api = require_api(args)
    path = norm_remote(args.path)
    if path == "/":
        raise ToolError("INVALID_PATH", "不能删除 iCloud Drive 根目录")
    if not args.yes:
        raise ToolError(
            "CONFIRM_REQUIRED",
            f"删除需要用户确认：请先向用户确认要删除 {path}，确认后带 --yes 重新运行。"
            " 默认会移入“最近删除”（可恢复）；加 --permanent 为永久删除。",
            detail={"path": path},
            exit_code=EXIT_CONFIRM,
        )
    node = _resolve(api, path)
    try:
        if args.permanent:
            node.delete()
        else:
            node.move_to_trash()
    except Exception as exc:
        raise ToolError("DELETE_FAILED", f"删除失败 {path}：{exc}") from exc
    return {
        "removed": path,
        "mode": "permanent" if args.permanent else "trash",
        "recoverable": not args.permanent,
    }


# ---------------------------------------------------------------------------
# selftest
# ---------------------------------------------------------------------------


def cmd_selftest(args: Any) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(name: str, fn) -> None:
        try:
            fn()
            checks.append({"name": name, "ok": True})
        except Exception as exc:  # noqa: BLE001
            checks.append({"name": name, "ok": False, "error": str(exc)})

    def expect(cond: bool, label: str) -> None:
        if not cond:
            raise AssertionError(label)

    check("norm_remote: relative -> absolute", lambda: expect(norm_remote("a/b") == "/a/b", "a/b"))
    check("norm_remote: backslashes", lambda: expect(norm_remote("a\\b") == "/a/b", "a\\b"))
    check("norm_remote: collapse slashes", lambda: expect(norm_remote("//a///b/") == "/a/b", "slashes"))
    check("norm_remote: dot segments", lambda: expect(norm_remote("/a/./b") == "/a/b", "dots"))
    check("norm_remote: root", lambda: expect(norm_remote("/") == "/", "root"))

    def _reject_parent() -> None:
        try:
            norm_remote("/a/../b")
        except ToolError:
            return
        raise AssertionError(".. should be rejected")

    check("norm_remote: reject ..", _reject_parent)

    check("_split root", lambda: expect(_split("/") == ("/", ""), "root split"))
    check("_split nested", lambda: expect(_split("/a/b") == ("/a", "b"), "nested split"))
    check("_join root", lambda: expect(_join("/", "x") == "/x", "join root"))
    check("_join nested", lambda: expect(_join("/a", "x") == "/a/x", "join nested"))
    check("_dirname/_basename", lambda: expect(_dirname("/a/b/c") == "/a/b" and _basename("/a/b/c") == "c", "dir/base"))

    def _pyicloud() -> None:
        from pyicloud import PyiCloudService  # noqa: F401

        import pyicloud

        expect(hasattr(pyicloud, "PyiCloudService"), "PyiCloudService missing")

    check("pyicloud import", _pyicloud)

    def _emit_json() -> None:
        payload = {"ok": True, "data": {"t": datetime(2026, 1, 1, tzinfo=timezone.utc)}}
        text = json.dumps(payload, ensure_ascii=False, default=_json_default)
        parsed = json.loads(text)
        expect(parsed["data"]["t"] == "2026-01-01T00:00:00Z", text)

    check("json serialization", _emit_json)

    failed = [c for c in checks if not c["ok"]]
    if failed:
        raise ToolError(
            "SELFTEST_FAILED",
            f"{len(failed)} 项自检失败",
            detail={"failed": failed, "checks": checks},
        )
    return {"passed": len(checks), "checks": checks}


# ---------------------------------------------------------------------------
# CLI 入口
# ---------------------------------------------------------------------------


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--email", help="Apple ID（默认取 ICLOUD_EMAIL 或已保存配置）")
    parser.add_argument(
        "--region",
        choices=["auto", "cn", "global"],
        help="iCloud 区域：auto(自动探测)/cn(中国区)/global(国际区)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(
        prog=TOOL_NAME,
        description="直接操作 iCloud Drive 的命令行工具（JSON 输出，不经过浏览器）。",
    )
    parser.add_argument("--version", action="version", version=f"{TOOL_NAME} {TOOL_VERSION}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    # auth
    p_auth = sub.add_parser("auth", help="登录 / 状态 / 退出")
    auth_sub = p_auth.add_subparsers(dest="auth_command", metavar="ACTION")
    auth_sub.required = True
    p_login = auth_sub.add_parser("login", help="登录 Apple ID（支持 App 专用密码或 2FA）")
    _add_common(p_login)
    p_login.add_argument("--code", help="6 位两步验证码")
    p_login.add_argument(
        "--wait-code",
        action="store_true",
        help="从 stdin 读取一行作为验证码（用于管道：printf '123456\\n' | ... --wait-code）",
    )
    p_login.add_argument(
        "--save-password", action="store_true", help="把密码保存到本地配置（权限 0600）"
    )
    p_login.set_defaults(handler=cmd_auth_login)

    p_astatus = auth_sub.add_parser("status", help="查看登录状态")
    _add_common(p_astatus)
    p_astatus.set_defaults(handler=cmd_auth_status)

    p_logout = auth_sub.add_parser("logout", help="清除本地会话")
    p_logout.set_defaults(handler=cmd_auth_logout)

    # 顶层 status 别名
    p_status = sub.add_parser("status", help="查看登录状态（auth status 的别名）")
    _add_common(p_status)
    p_status.set_defaults(handler=cmd_status)

    p_quota = sub.add_parser("quota", help="查看 iCloud 存储用量")
    _add_common(p_quota)
    p_quota.set_defaults(handler=cmd_quota)

    p_ls = sub.add_parser("ls", help="列出 iCloud Drive 目录")
    _add_common(p_ls)
    p_ls.add_argument("path", nargs="?", default="/", help="远程路径（默认 /）")
    p_ls.set_defaults(handler=cmd_ls)

    p_stat = sub.add_parser("stat", help="查看单个文件/文件夹信息")
    _add_common(p_stat)
    p_stat.add_argument("path", help="远程路径")
    p_stat.set_defaults(handler=cmd_stat)

    p_search = sub.add_parser("search", help="按文件名递归搜索")
    _add_common(p_search)
    p_search.add_argument("query", help="文件名关键字")
    p_search.add_argument("--path", default="/", help="搜索起点（默认 /）")
    p_search.add_argument("--limit", type=int, default=50, help="最多返回条数（默认 50）")
    p_search.add_argument("--max-depth", type=int, default=4, help="最大目录深度（默认 4）")
    p_search.add_argument("--case-sensitive", action="store_true", help="区分大小写")
    p_search.set_defaults(handler=cmd_search)

    p_upload = sub.add_parser("upload", help="上传本地文件/文件夹到 iCloud Drive")
    _add_common(p_upload)
    p_upload.add_argument("local", help="本地文件或文件夹")
    p_upload.add_argument("remote", help="iCloud Drive 目标路径（目录或目标文件名）")
    p_upload.add_argument("--name", help="目标文件名（仅单文件）")
    p_upload.add_argument("--overwrite", action="store_true", help="目标已存在时覆盖（旧文件移入“最近删除”）")
    p_upload.add_argument("-r", "--recursive", action="store_true", help="递归上传文件夹")
    p_upload.set_defaults(handler=cmd_upload)

    p_download = sub.add_parser("download", help="从 iCloud Drive 下载到本地")
    _add_common(p_download)
    p_download.add_argument("remote", help="iCloud Drive 远程路径")
    p_download.add_argument("local", help="本地目标路径（文件或目录）")
    p_download.add_argument("--force", action="store_true", help="覆盖已存在的本地文件")
    p_download.add_argument("-r", "--recursive", action="store_true", help="递归下载文件夹")
    p_download.set_defaults(handler=cmd_download)

    p_mkdir = sub.add_parser("mkdir", help="新建文件夹")
    _add_common(p_mkdir)
    p_mkdir.add_argument("path", help="远程路径")
    p_mkdir.add_argument("-p", "--parents", action="store_true", help="自动创建缺失的上级目录（已存在不报错）")
    p_mkdir.set_defaults(handler=cmd_mkdir)

    p_mv = sub.add_parser("mv", help="移动或重命名")
    _add_common(p_mv)
    p_mv.add_argument("src", help="源路径")
    p_mv.add_argument("dst", help="目标路径（已存在目录则移动进去，否则作为新名字）")
    p_mv.set_defaults(handler=cmd_mv)

    p_rm = sub.add_parser("rm", help="删除文件/文件夹（默认移入“最近删除”，需 --yes）")
    _add_common(p_rm)
    p_rm.add_argument("path", help="远程路径")
    p_rm.add_argument("--yes", action="store_true", help="确认删除（必须由用户明确同意后使用）")
    p_rm.add_argument("--permanent", action="store_true", help="永久删除（不可恢复）")
    p_rm.set_defaults(handler=cmd_rm)

    p_selftest = sub.add_parser("selftest", help="离线自检（不联网、不需要账号）")
    p_selftest.set_defaults(handler=cmd_selftest)

    return parser


def main(argv: list[str] | None = None) -> int:
    _utf8_streams()
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        handler = getattr(args, "handler", None)
        if handler is None:
            raise ToolError("USAGE", "未知命令", exit_code=EXIT_USAGE)
        return _emit_ok(handler(args))
    except ToolError as err:
        return _emit_error(err)
    except KeyboardInterrupt:
        return _emit_error(ToolError("INTERRUPTED", "已中断"))
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        return _emit_error(ToolError("INTERNAL_ERROR", f"未预期的错误：{exc}"))


if __name__ == "__main__":
    sys.exit(main())
