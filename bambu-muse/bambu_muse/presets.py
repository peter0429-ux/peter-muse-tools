"""展开 Bambu Studio BBL 预设的 inherits / include 继承链，得到 CLI 可用的“完整配置”。

Bambu Studio 命令行不认 resources/profiles/BBL 下的差异 JSON（叶节点只写了几项差异），
必须先把 inherits 链和 include 模板合并成完整配置再交给 --load-settings / --load-filaments。

v0.6.1 起除了 Studio 自带的 resources/profiles/BBL，还会索引用户自建预设目录
（Linux: ~/.config/BambuStudio/user/<uid>/…；Flatpak: ~/.var/app/com.bambulab.BambuStudio/config/…；
Windows: %APPDATA%/BambuStudio/user/<uid>/…），用户自己建的耗材预设（如“大简 PETG HF”）也能列出来、
选出来、被自动换预设选中。`origin(kind, name)` 可区分预设来源是 system 还是 user。
"""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Iterable

SKIP_KEYS = {"inherits", "include", "instantiation", "name", "type", "from", "setting_id",
             "filament_id", "filament_vendor", "version", "compatible_printers",
             "compatible_printers_condition", "compatible_prints", "compatible_prints_condition"}


class PresetError(LookupError):
    pass


def find_user_preset_dirs(extra: str = "") -> list[Path]:
    """找出本机 Bambu Studio 的用户自建预设目录（每个目录下含 filament/ machine/ process/）。

    extra 非空时优先用它（config.json 的 studio.user_dir）；同时扫描各平台常见位置：
      * Linux:   ~/.config/BambuStudio/user/<uid>
                 ~/.var/app/com.bambulab.BambuStudio/config/BambuStudio/user/<uid>（Flatpak）
                 ~/.var/app/com.bambulab.BambuStudio/data/BambuStudio/user/<uid>
      * Windows: %APPDATA%/BambuStudio/user/<uid>
      * macOS:   ~/Library/Application Support/BambuStudio/user/<uid>
    只返回真实存在、且至少有一个预设子目录的路径。
    """
    home = Path.home()
    bases: list[Path] = []
    if extra:
        bases.append(Path(os.path.expanduser(extra)))
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA")
        if appdata:
            bases.append(Path(appdata) / "BambuStudio" / "user")
    elif sys.platform == "darwin":
        bases.append(home / "Library" / "Application Support" / "BambuStudio" / "user")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            bases.append(Path(xdg) / "BambuStudio" / "user")
        bases.append(home / ".config" / "BambuStudio" / "user")
        for sub in ("config", "data"):
            bases.append(home / ".var" / "app" / "com.bambulab.BambuStudio" / sub / "BambuStudio" / "user")
        bases.append(home / "snap" / "bambu-studio" / "current" / ".config" / "BambuStudio" / "user")
    # 基础目录下的 <uid> 子目录（Studio 实际把预设放在 user/<数字>/ 里）
    expanded: list[Path] = []
    for b in bases:
        expanded.append(b)
        try:
            for sub in sorted(b.iterdir()):
                if sub.is_dir():
                    expanded.append(sub)
        except OSError:
            continue
    out: list[Path] = []
    seen: set[str] = set()
    for d in expanded:
        try:
            if not d.is_dir():
                continue
            if not any((d / k).is_dir() for k in ("filament", "machine", "process")):
                continue
            key = str(d.resolve()).lower()
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(d)
    return out


class PresetLibrary:
    def __init__(self, profiles_dir: str | Path, user_dirs: Iterable[str | Path] | None = None):
        self.root = Path(profiles_dir)
        if not (self.root / "machine").is_dir() or not (self.root / "process").is_dir():
            raise PresetError(f"不是有效的 BBL profiles 目录：{self.root}")
        self.user_dirs: list[Path] = []
        for d in (user_dirs or []):
            try:
                p = Path(d)
                if p.is_dir():
                    self.user_dirs.append(p)
            except OSError:
                continue
        self._by_kind: dict[str, dict[str, Path]] = {}
        self._origin: dict[tuple[str, str], str] = {}
        self._cache: dict[tuple[str, str], dict] = {}
        for kind in ("machine", "process", "filament"):
            self._by_kind[kind] = self._index(kind)

    # ---- 索引 ----
    def _scan_dir(self, kind: str, d: Path, idx: dict[str, Path], origin: str) -> None:
        if not d.is_dir():
            return
        for f in sorted(d.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            name = data.get("name") or f.stem
            if name in idx:
                continue          # 系统预设优先；同名用户预设不覆盖
            idx[name] = f
            self._origin[(kind, name)] = origin

    def _index(self, kind: str) -> dict[str, Path]:
        idx: dict[str, Path] = {}
        self._scan_dir(kind, self.root / kind, idx, "system")
        for ud in self.user_dirs:
            self._scan_dir(kind, ud / kind, idx, "user")
        return idx

    def origin(self, kind: str, name: str) -> str:
        """预设来源：'system'（Studio 自带）或 'user'（用户自建）。"""
        return self._origin.get((kind, name), "system")

    # ---- 解析 ----
    def _merge(self, parent: dict, child: dict) -> dict:
        out = dict(parent)
        for k, v in child.items():
            if k in ("inherits", "include", "instantiation", "name", "type", "from", "setting_id",
                     "filament_id", "setting_id_"):
                continue
            out[k] = copy.deepcopy(v)
        return out

    def _resolve(self, kind: str, name: str, stack: tuple[str, ...]) -> dict:
        key = (kind, name)
        if key in self._cache:
            return copy.deepcopy(self._cache[key])
        if name in stack:
            raise PresetError(f"预设继承出现环：{' -> '.join(stack + (name,))}")
        idx = self._by_kind[kind]
        path = idx.get(name)
        if path is None:
            raise PresetError(self._not_found(kind, name))
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise PresetError(f"读取预设失败：{path}：{exc}") from exc

        merged: dict = {}
        parent_name = raw.get("inherits")
        if parent_name:
            if parent_name in idx:
                merged = self._resolve(kind, parent_name, stack + (name,))
            else:
                # 某些预设 inherits 指向不存在的基础项，保持宽容
                pass
        for inc in raw.get("include") or []:
            if inc in idx:
                tmpl = self._resolve(kind, inc, stack + (name,))
                for k, v in tmpl.items():
                    if k in SKIP_KEYS:
                        continue
                    merged[k] = copy.deepcopy(v)
        for k, v in raw.items():
            if k in ("inherits", "include"):
                continue
            merged[k] = copy.deepcopy(v)
        self._cache[key] = copy.deepcopy(merged)
        return merged

    def resolve(self, kind: str, name: str) -> dict:
        """返回完整配置 dict（含 type/name 等元字段）。"""
        if kind not in self._by_kind:
            raise PresetError(f"未知预设类型：{kind}")
        return self._resolve(kind, name, ())

    def _not_found(self, kind: str, name: str) -> str:
        close = self.suggest(kind, name)
        tail = "；相近的有：" + "、".join(close[:6]) if close else ""
        return f"{kind} 预设不存在：{name}{tail}"

    # ---- 列举 ----
    def list(self, kind: str, query: str = "") -> list[str]:
        """列出可实例化（非模板、非基础项）的预设名（系统 + 用户自建）。"""
        idx = self._by_kind.get(kind) or {}
        names: list[str] = []
        q = (query or "").strip().lower()
        for name, p in idx.items():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if raw.get("instantiation") is False:
                continue
            if name.startswith("fdm_") or "template" in name.lower():
                continue
            if q and q not in name.lower():
                continue
            names.append(name)
        return sorted(set(names))

    def suggest(self, kind: str, name: str, limit: int = 8) -> list[str]:
        q = (name or "").lower()
        toks = [t for t in q.replace("@", " ").replace("_", " ").split() if t]

        def score(n: str) -> int:
            nl = n.lower()
            s = sum(1 for t in toks if t in nl)
            # 机型字样（x2d / a1 等）权重更高
            for t in toks:
                if any(ch.isdigit() for ch in t) and t in nl:
                    s += 2
            return s

        names = self.list(kind)
        names.sort(key=lambda n: (-score(n), len(n)))
        return [n for n in names if score(n) > 0][:limit] or names[:limit]


def pick(names: Iterable[str], want: str) -> str | None:
    """在候选名里找精确/不区分大小写匹配，找不到返回 None。"""
    want_l = want.strip().lower()
    for n in names:
        if n == want:
            return n
    for n in names:
        if n.lower() == want_l:
            return n
    return None
