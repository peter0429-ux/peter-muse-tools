"""探测本机安装的 Bambu Studio（二进制 / 资源目录 / 运行前缀）。"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Studio:
    cmd: list[str]                     # 基础命令（不含 xvfb 前缀）
    binary: Path | None = None         # 对应的可执行文件（flatpak 包装时可能为 None）
    resources: Path | None = None      # 含 profiles/BBL 的 resources 目录
    kind: str = "native"               # native | appimage | extracted | flatpak | windows
    notes: list[str] = field(default_factory=list)

    @property
    def profiles_dir(self) -> Path | None:
        if self.resources and (self.resources / "profiles" / "BBL").is_dir():
            return self.resources / "profiles" / "BBL"
        return None


def _is_profiles_dir(p: Path) -> bool:
    return (p / "profiles" / "BBL" / "machine").is_dir() and (p / "profiles" / "BBL" / "process").is_dir()


def _resources_near(binary: Path) -> Path | None:
    """从二进制位置往上/往下找 resources 目录。"""
    b = binary
    cands: list[Path] = []
    for parent in list(b.parents)[:4]:
        cands += [parent / "resources", parent / "share" / "BambuStudio" / "resources",
                  parent / "Resources"]
    # 解包的 AppImage：<squashfs-root>/bin/bambu-studio 与 <squashfs-root>/resources
    cands.append(b.parent / "resources")
    cands.append(b.parent.parent / "resources")
    cands.append(b.parent.parent / "share" / "BambuStudio" / "resources")
    seen: set[str] = set()
    for c in cands:
        key = str(c)
        if key in seen:
            continue
        seen.add(key)
        try:
            if c.is_dir() and _is_profiles_dir(c):
                return c
        except OSError:
            continue
    return None


def _flatpak_resources() -> Path | None:
    roots = [
        Path.home() / ".local" / "share" / "flatpak" / "app" / "com.bambulab.BambuStudio",
        Path("/var/lib/flatpak/app/com.bambulab.BambuStudio"),
    ]
    for root in roots:
        for sub in ("current/active/files/share/BambuStudio/resources",
                    "current/active/files/resources",
                    "current/active/files/BambuStudio/resources"):
            p = root / sub
            try:
                if p.is_dir() and _is_profiles_dir(p):
                    return p
            except OSError:
                continue
    return None


def _which_any(names: list[str]) -> Path | None:
    for n in names:
        w = shutil.which(n)
        if w:
            return Path(w)
    return None


def locate(cfg: dict) -> Studio:
    """按 配置 → PATH → 常见安装位置 的顺序找 Bambu Studio。找不到抛 FileNotFoundError。"""
    scfg = cfg.get("studio") or {}
    forced_bin = str(scfg.get("bin") or "").strip()
    forced_res = str(scfg.get("resources") or "").strip()
    notes: list[str] = []

    binary: Path | None = None
    kind = "native"
    cmd: list[str] | None = None

    if forced_bin:
        p = Path(os.path.expanduser(forced_bin))
        if not p.exists():
            raise FileNotFoundError(f"配置的 studio.bin 不存在：{p}")
        binary = p
        if p.name.lower().endswith(".appimage"):
            kind = "appimage"
        if p.name.lower().endswith("apprun") or "squashfs-root" in str(p):
            kind = "extracted"
        cmd = [str(p)]

    if cmd is None:
        w = _which_any(["bambu-studio", "BambuStudio", "bambu-studio.exe"])
        if w:
            binary = w
            cmd = [str(w)]

    if cmd is None and sys.platform.startswith("linux"):
        home = Path.home()
        fixed = [
            "/opt/bambu-studio/squashfs-root/AppRun",
            "/opt/bambu-studio/squashfs-root/bin/bambu-studio",
            "/opt/BambuStudio/squashfs-root/AppRun",
            "/opt/BambuStudio/squashfs-root/bin/bambu-studio",
            str(home / "bambu-studio" / "squashfs-root" / "AppRun"),
            str(home / "bambu-studio" / "squashfs-root" / "bin" / "bambu-studio"),
            str(home / "Applications" / "squashfs-root" / "AppRun"),
            str(home / "Applications" / "squashfs-root" / "bin" / "bambu-studio"),
        ]
        for f in fixed:
            if os.path.isfile(f) and os.access(f, os.X_OK):
                binary = Path(f)
                kind = "extracted" if "squashfs-root" in f else "native"
                cmd = [f]
                break
        if cmd is None:
            patterns = [
                str(home / "Applications" / "*[Bb]ambu*[Ss]tudio*.AppImage"),
                str(home / "Downloads" / "*[Bb]ambu*[Ss]tudio*.AppImage"),
                "/opt/*[Bb]ambu*[Ss]tudio*.AppImage",
            ]
            for pat in patterns:
                hits = sorted(glob.glob(pat))
                if hits:
                    binary = Path(hits[-1])
                    kind = "appimage"
                    cmd = [str(binary)]
                    notes.append("使用 AppImage；若报 FUSE 相关错误，请执行 "
                                 f"`{binary} --appimage-extract` 后把 studio.bin 指向 squashfs-root/AppRun")
                    break
        if cmd is None and shutil.which("flatpak"):
            try:
                r = subprocess.run(["flatpak", "info", "com.bambulab.BambuStudio"],
                                   capture_output=True, timeout=15)
                if r.returncode == 0:
                    kind = "flatpak"
                    cmd = ["flatpak", "run", "--filesystem=host", "--command=bambu-studio",
                           "com.bambulab.BambuStudio"]
                    notes.append("通过 flatpak 运行；请确认已 `flatpak override --user --filesystem=host "
                                 "com.bambulab.BambuStudio` 或在安装时授权家目录")
            except Exception:  # noqa: BLE001
                pass

    if cmd is None and sys.platform.startswith("win"):
        for cand in [
            r"C:\Program Files\Bambu Studio\bambu-studio.exe",
            str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Bambu Studio" / "bambu-studio.exe"),
        ]:
            if os.path.isfile(cand):
                binary = Path(cand)
                kind = "windows"
                cmd = [cand]
                break

    if cmd is None:
        raise FileNotFoundError(
            "找不到 Bambu Studio。请在配置 config.json 的 studio.bin 里填 bambu-studio 可执行文件路径"
            "（AppImage / 解包的 squashfs-root/AppRun / PATH 里的 bambu-studio 均可）。")

    resources: Path | None = None
    if forced_res:
        r = Path(os.path.expanduser(forced_res))
        if r.is_dir() and _is_profiles_dir(r):
            resources = r
        else:
            notes.append(f"配置的 studio.resources 不像 resources 目录（缺 profiles/BBL）：{r}")
    if resources is None and binary is not None:
        resources = _resources_near(binary)
    if resources is None and kind == "flatpak":
        resources = _flatpak_resources()

    return Studio(cmd=cmd, binary=binary, resources=resources, kind=kind, notes=notes)


def run_prefix(cfg: dict, studio: Studio) -> list[str]:
    """真正执行时加在 studio 命令前面的前缀（Linux 无显示时套 xvfb-run）。"""
    scfg = cfg.get("studio") or {}
    use_xvfb = scfg.get("use_xvfb", True)
    if studio.kind == "flatpak":
        # flatpak run 需要主机显示，无显示时同样需要 xvfb
        pass
    if (sys.platform.startswith("linux") and use_xvfb and not os.environ.get("DISPLAY")
            and not os.environ.get("WAYLAND_DISPLAY")):
        xvfb = shutil.which("xvfb-run")
        if xvfb:
            return [xvfb, "-a"]
        raise RuntimeError(
            "当前没有 DISPLAY，也没装 xvfb-run，Bambu Studio 命令行会因缺少图形环境失败。"
            "请先 `sudo apt install -y xvfb`（或在桌面会话里运行）。")
    return []


def describe(studio: Studio) -> str:
    return f"{' '.join(studio.cmd)} (kind={studio.kind}, profiles={studio.profiles_dir})"
