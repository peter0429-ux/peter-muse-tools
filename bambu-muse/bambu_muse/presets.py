"""展开 Bambu Studio BBL 预设的 inherits / include 继承链，得到 CLI 可用的“完整配置”。

Bambu Studio 命令行不认 resources/profiles/BBL 下的差异 JSON（叶节点只写了几项差异），
必须先把 inherits 链和 include 模板合并成完整配置再交给 --load-settings / --load-filaments。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Iterable

SKIP_KEYS = {"inherits", "include", "instantiation", "name", "type", "from", "setting_id",
             "filament_id", "filament_vendor", "version", "compatible_printers",
             "compatible_printers_condition", "compatible_prints", "compatible_prints_condition"}


class PresetError(LookupError):
    pass


class PresetLibrary:
    def __init__(self, profiles_dir: str | Path):
        self.root = Path(profiles_dir)
        if not (self.root / "machine").is_dir() or not (self.root / "process").is_dir():
            raise PresetError(f"不是有效的 BBL profiles 目录：{self.root}")
        self._by_kind: dict[str, dict[str, Path]] = {}
        self._cache: dict[tuple[str, str], dict] = {}
        for kind in ("machine", "process", "filament"):
            self._by_kind[kind] = self._index(kind)

    # ---- 索引 ----
    def _index(self, kind: str) -> dict[str, Path]:
        idx: dict[str, Path] = {}
        d = self.root / kind
        if not d.is_dir():
            return idx
        for f in sorted(d.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            name = data.get("name") or f.stem
            idx[name] = f
        return idx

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
        """列出可实例化（非模板、非基础项）的预设名。"""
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
