"""环境自检（bambu_doctor / `bambu-muse doctor`）。"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from . import __version__
from . import config as _config
from .cloud import engine_status
from .presets import PresetError, PresetLibrary, find_user_preset_dirs
from .studio import locate


def report(cfg: dict) -> dict:
    checks: list[dict] = []
    hints: list[str] = []

    def add(name: str, ok: bool, detail: str = "", hint: str = "", optional: bool = False) -> None:
        item = {"name": name, "ok": bool(ok), "detail": detail}
        if optional:
            item["optional"] = True
        checks.append(item)
        if not ok and hint:
            hints.append(hint)

    py_ok = sys.version_info >= (3, 10)
    add("python>=3.10", py_ok, sys.version.split()[0], "升级 Python 到 3.10+")

    # Studio
    studio = None
    profiles_dir = None
    try:
        studio = locate(cfg)
        add("studio", True, " ".join(studio.cmd) + (f" [{studio.kind}]" if studio.kind else ""))
        if studio.profiles_dir is not None:
            profiles_dir = studio.profiles_dir
            add("studio_profiles", True, str(profiles_dir))
        else:
            add("studio_profiles", False, f"未在 {studio.resources} 找到 profiles/BBL",
                "把 config.json 的 studio.resources 指向 Bambu Studio 的 resources 目录（里面应有 profiles/BBL）")
    except Exception as exc:  # noqa: BLE001
        add("studio", False, str(exc),
            "在 config.json 的 studio.bin 填 bambu-studio 可执行文件路径（AppImage / 解包的 squashfs-root/AppRun / PATH 均可）")

    # 图形环境（Linux）
    if sys.platform.startswith("linux"):
        has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        has_xvfb = bool(shutil.which("xvfb-run"))
        use_xvfb = bool((cfg.get("studio") or {}).get("use_xvfb", True))
        add("display_or_xvfb", has_display or (has_xvfb and use_xvfb),
            "DISPLAY 已设置" if has_display else ("检测到 xvfb-run" if has_xvfb else "无 DISPLAY 且无 xvfb-run"),
            "Bambu Studio 命令行也需要图形环境：sudo apt install -y xvfb（保持 studio.use_xvfb=true）")

    # 预设
    lib = None
    if profiles_dir is not None:
        try:
            extra = str((cfg.get("studio") or {}).get("user_dir") or "").strip()
            udirs = find_user_preset_dirs(extra)
            lib = PresetLibrary(profiles_dir, user_dirs=udirs)
            n_user = sum(1 for n in lib.list("filament") if lib.origin("filament", n) == "user")
            add("preset_index", True,
                f"machine {len(lib.list('machine'))} / process {len(lib.list('process'))} / filament {len(lib.list('filament'))}"
                f"（其中用户自建耗材预设 {n_user} 个）")
            add("user_presets", True,
                ("用户预设目录：" + "、".join(str(d) for d in udirs)) if udirs
                else "未发现用户自建预设目录（只用 Studio 系统预设）；如你的自建预设不在默认位置，在 config.json 的 studio.user_dir 填目录",
                "用户自建耗材预设（如“大简 PETG HF”）读不到时：确认 Studio 里保存过该预设，并把 studio.user_dir 指向 "
                "~/.config/BambuStudio/user/<你的用户ID>（Flatpak 在 ~/.var/app/com.bambulab.BambuStudio/config/BambuStudio/user/…）")
        except PresetError as exc:
            add("preset_index", False, str(exc), "确认 studio.resources 指向的目录是完整安装的 resources")

    printers = cfg.get("printers") or {}
    if lib is not None:
        for key, pconf in printers.items():
            bad: list[str] = []
            for label, kind, fld in (("machine", "machine", "machine_preset"),
                                     ("process", "process", "process_preset"),
                                     ("filament", "filament", "filament_preset")):
                val = str(pconf.get(fld) or "")
                try:
                    hit = any(n.lower() == val.lower() for n in lib.list(kind))
                except Exception:  # noqa: BLE001
                    hit = False
                if not hit:
                    bad.append(f"{label}:{val}")
            add(f"printer:{key}", not bad,
                (f"{pconf.get('label', '')} 预设齐全" if not bad else "缺/拼错预设 " + "、".join(bad)),
                f"用 `bambu-muse presets --kind process --query {pconf.get('model', '')}` 查看正确预设名并改 config.json 的 printers.{key}")

    # 引擎
    est = engine_status(cfg)
    add("engine", est["available"], est["reason"] or f"就绪（{est['entry']}）",
        "运行 scripts/install_engine.sh 安装 bambu-cloud-mcp（云上传/起打/状态/控制都靠它）；"
        "否则只能切片，不能从云电脑起打")

    # MakerWorld 的公开目录无需登录。此处仅检查下载配置，不打开授权文件或连接站点。
    mw = cfg.get("makerworld") or {}
    for site, title in (("cn", "国内站"), ("global", "国际站")):
        key = site + "_token_file"
        filename = mw.get(key)
        if filename:
            try:
                path = Path(filename).expanduser()
                ready = path.is_absolute() and path.is_file() and os.access(path, os.R_OK)
            except (OSError, RuntimeError, TypeError, ValueError):
                ready = False
            detail = "已配置授权文件，未验证有效性" if ready else f"请检查 makerworld.{key} 的路径与读取权限"
        elif site == "global":
            ready = est["available"]
            detail = ("使用云引擎，未验证 MakerWorld 登录状态" if ready else
                      "未找到可用云引擎，也未配置 makerworld.global_token_file")
        else:
            ready = False
            detail = "搜索和查看配置可用，下载需配置 makerworld.cn_token_file"
        add(f"makerworld_{site}", ready, f"MakerWorld {title} · {detail}", optional=True)

    # jobs 目录
    try:
        jd = _config.jobs_dir(cfg)
        add("jobs_dir", True, str(jd))
    except Exception as exc:  # noqa: BLE001
        add("jobs_dir", False, str(exc), "检查 jobs_dir 路径与权限")

    add("server_token", bool(cfg.get("server", {}).get("token")),
        "已生成" if cfg.get("server", {}).get("token") else "空",
        "运行 `bambu-muse token --new` 生成访问令牌")

    # 拓竹 Wiki（可选：断网/被墙只影响自动查资料与卡片里的 Wiki 参考，不影响切片/起打）
    from . import wiki as _wiki
    if not _wiki.enabled(cfg):
        add("wiki", True, "已关闭（wiki.enabled=false）", optional=True)
    else:
        wr = _wiki.ping(cfg)
        add("wiki", wr["ok"], wr["detail"],
            "云电脑访问不了 wiki.bambulab.com：切片/起打仍可用，只是卡片里没有 Wiki 参考；"
            "需要时检查出网/代理，或设 wiki.enabled=false 关掉自动查询", optional=True)

    ok = all(c["ok"] for c in checks if not c.get("optional"))
    return {
        "app": "bambu-muse",
        "version": __version__,
        "ok": ok,
        "config_path": str(_config.config_path()),
        "server": {"host": cfg["server"].get("host"), "port": cfg["server"].get("port")},
        "printers": {k: v.get("label") or v.get("model") for k, v in printers.items()},
        "default_printer": cfg.get("default_printer"),
        "checks": checks,
        "hints": hints,
    }
