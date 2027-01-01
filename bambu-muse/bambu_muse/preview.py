"""切片缩略图兜底：Bambu Studio 无头环境下没写出 plate_N.png 时，自己渲染一张预览图。

背景：Linux 无头 / 容器里的 Bambu Studio 在缺少 OpenGL/EGL 时不会生成
`Metadata/plate_N.png`（上游就有 “CLI Preview Generation” 的 issue / PR）。
这里只用标准库：STL / 3MF / OBJ 网格 → 等轴测投影 + 平面着色 + z-buffer → PNG。
"""
from __future__ import annotations

import math
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from array import array
from pathlib import Path

DEFAULT_COLOR = (57, 197, 187)   # 初音青 #39C5BB
SIZE = 512


# --------------------------------------------------------------------------- #
# 取已有 PNG（输入是 3mf 项目文件时，可能自带盘面缩略图）
# --------------------------------------------------------------------------- #

def extract_model_png(model_path: str | Path, out_dir: str | Path) -> Path | None:
    src = Path(model_path)
    if src.suffix.lower() != ".3mf":
        return None
    out = Path(out_dir) / "preview.png"
    try:
        with zipfile.ZipFile(src) as zf:
            names = sorted(zf.namelist())
            pick = next((n for n in (f"Metadata/plate_{p}.png" for p in (1, 2, 3)) if n in names), None)
            if pick is None:
                pick = next((n for n in names if re.fullmatch(r"Metadata/plate_\d+\.png", n)), None)
            if pick is None:
                return None
            data = zf.read(pick)
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        return out
    except (OSError, zipfile.BadZipFile, KeyError):
        return None


# --------------------------------------------------------------------------- #
# 网格读取：统一返回 [( (x,y,z),(x,y,z),(x,y,z) ), ...]
# --------------------------------------------------------------------------- #

def _tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _triangles_3mf(path: Path) -> list:
    tris = []
    try:
        with zipfile.ZipFile(path) as zf:
            names = [n for n in zf.namelist() if n.startswith("3D/") and n.endswith(".model")]
            for name in names:
                try:
                    root = ET.fromstring(zf.read(name))
                except (ET.ParseError, KeyError):
                    continue
                for mesh in root.iter():
                    if _tag(mesh.tag) != "mesh":
                        continue
                    verts: list[tuple[float, float, float]] = []
                    faces: list[tuple[int, int, int]] = []
                    for el in mesh.iter():
                        t = _tag(el.tag)
                        if t == "vertex":
                            try:
                                verts.append((float(el.get("x")), float(el.get("y")), float(el.get("z"))))
                            except (TypeError, ValueError):
                                verts.append((0.0, 0.0, 0.0))
                        elif t == "triangle":
                            try:
                                faces.append((int(el.get("v1")), int(el.get("v2")), int(el.get("v3"))))
                            except (TypeError, ValueError):
                                continue
                    for a, b, c in faces:
                        if 0 <= a < len(verts) and 0 <= b < len(verts) and 0 <= c < len(verts):
                            tris.append((verts[a], verts[b], verts[c]))
    except (OSError, zipfile.BadZipFile):
        return []
    return tris


def _triangles_obj(path: Path) -> list:
    verts: list[tuple[float, float, float]] = []
    tris = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("v "):
            parts = s.split()
            if len(parts) >= 4:
                try:
                    verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
                except ValueError:
                    verts.append((0.0, 0.0, 0.0))
        elif s.startswith("f "):
            idx = []
            for tok in s.split()[1:]:
                head = tok.split("/")[0]
                try:
                    i = int(head)
                except ValueError:
                    idx = []
                    break
                idx.append(i - 1 if i > 0 else len(verts) + i)
            if len(idx) >= 3:
                for k in range(1, len(idx) - 1):
                    a, b, c = idx[0], idx[k], idx[k + 1]
                    if all(0 <= x < len(verts) for x in (a, b, c)):
                        tris.append((verts[a], verts[b], verts[c]))
    return tris


def _load_triangles(path: Path) -> list:
    ext = path.suffix.lower()
    if ext == ".stl":
        from .review import _stl_triangles
        try:
            return _stl_triangles(path)
        except Exception:  # noqa: BLE001
            return []
    if ext == ".3mf":
        return _triangles_3mf(path)
    if ext == ".obj":
        return _triangles_obj(path)
    return []


# --------------------------------------------------------------------------- #
# 颜色 / PNG
# --------------------------------------------------------------------------- #

def _parse_color(color, fallback: tuple[int, int, int] = DEFAULT_COLOR) -> tuple[int, int, int]:
    s = str(color or "").strip().lstrip("#")
    if len(s) == 8:      # RGBA（AMS 返回 #RRGGBBAA）
        s = s[:6]
    if len(s) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in s):
        r, g, b = int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
        # 太暗的耗材（黑/深灰）在深色背景上看不清，抬一点亮度
        if max(r, g, b) < 86:
            mix = 0.38
            r = int(r + (255 - r) * mix)
            g = int(g + (255 - g) * mix)
            b = int(b + (255 - b) * mix)
        return r, g, b
    return fallback


def _write_png(path: Path, width: int, height: int, rgb: bytearray) -> None:
    stride = width * 3
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw.extend(rgb[y * stride:(y + 1) * stride])

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
           + chunk(b"IEND", b""))
    path.write_bytes(png)


# --------------------------------------------------------------------------- #
# 渲染
# --------------------------------------------------------------------------- #

def render_preview(model_path: str | Path, out_dir: str | Path, *,
                   color=None, size: int = SIZE) -> Path | None:
    """从模型网格渲染一张 512×512 等轴测预览图；失败返回 None（绝不抛错）。"""
    try:
        return _render(Path(model_path), Path(out_dir), color, int(size))
    except Exception:  # noqa: BLE001
        return None


def _render(src: Path, out_dir: Path, color, size: int) -> Path | None:
    tris = _load_triangles(src)
    if not tris:
        return None
    # 顶点范围
    xs = [p[0] for t in tris for p in t]
    ys = [p[1] for t in tris for p in t]
    zs = [p[2] for t in tris for p in t]
    if not xs:
        return None
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    zmin, zmax = min(zs), max(zs)
    dx, dy, dz = xmax - xmin, ymax - ymin, zmax - zmin
    span = max(dx, dy, dz, 1e-6)
    cx, cy = (xmin + xmax) / 2, (ymin + ymax) / 2
    zc = (zmin + zmax) / 2
    scale = 1.0 / span

    # 等轴测角度：绕 Z 转 yaw，再俯视 pitch
    yaw = math.radians(-38.0)
    pitch = math.radians(30.0)
    cyaw, syaw = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)

    def view(x: float, y: float, z: float) -> tuple[float, float, float]:
        x -= cx
        y -= cy
        z -= zc
        x *= scale
        y *= scale
        z *= scale
        x1 = x * cyaw - y * syaw
        y1 = x * syaw + y * cyaw
        right = x1
        up = z * cp + y1 * sp
        depth = -y1 * cp + z * sp
        return right, up, depth

    # 床面（装饰用）：围绕模型水平中心、1.55 倍模型水平尺寸
    bed_half = max(dx, dy, span * 0.4) * 0.78
    bx, by = cx, cy
    zbed = zmin - 0.001 * span
    bed_pts = [(bx - bed_half, by - bed_half, zbed), (bx + bed_half, by - bed_half, zbed),
               (bx + bed_half, by + bed_half, zbed), (bx - bed_half, by + bed_half, zbed)]

    # 先把模型顶点投影一遍（只算一次），再拟合画布
    proj: list[tuple[float, float, float]] = []
    for t in tris:
        a = view(*t[0]); b = view(*t[1]); c = view(*t[2])
        proj.append((a, b, c))
    bed_v = [view(*p) for p in bed_pts]

    all_r = [p[0] for tri in proj for p in tri] + [p[0] for p in bed_v]
    all_u = [p[1] for tri in proj for p in tri] + [p[1] for p in bed_v]
    rmin, rmax = min(all_r), max(all_r)
    umin, umax = min(all_u), max(all_u)
    pad = 30.0
    k = (size - pad * 2) / max(rmax - rmin, umax - umin, 1e-6)
    ox = (size - (rmax - rmin) * k) / 2 - rmin * k
    oy = (size - (umax - umin) * k) / 2 + umax * k   # 屏幕 y 向下

    def scr(p: tuple[float, float, float]) -> tuple[float, float, float]:
        r, u, d = p
        return ox + r * k, oy - u * k, d

    # 背景：竖向渐变 + 中心柔光
    W = H = size
    buf = bytearray(W * H * 3)
    top = (21, 34, 43)
    bot = (10, 17, 22)
    gx, gy = W * 0.5, H * 0.40
    rad2 = (W * 0.58) ** 2
    for y in range(H):
        t = y / max(H - 1, 1)
        r0 = int(top[0] + (bot[0] - top[0]) * t)
        g0 = int(top[1] + (bot[1] - top[1]) * t)
        b0 = int(top[2] + (bot[2] - top[2]) * t)
        base = y * W * 3
        dy2 = (y - gy) ** 2
        for x in range(W):
            dist = (x - gx) ** 2 + dy2
            glow = max(0.0, 1.0 - dist / rad2)
            glow = glow * glow
            i = base + x * 3
            buf[i] = min(255, r0 + int(14 * glow))
            buf[i + 1] = min(255, g0 + int(22 * glow))
            buf[i + 2] = min(255, b0 + int(25 * glow))

    zbuf = array("f", [-1e9]) * (W * H)

    def fill_tri(p1, p2, p3, rgb, z_bias=0.0):
        x1, y1, z1 = p1; x2, y2, z2 = p2; x3, y3, z3 = p3
        z1 += z_bias; z2 += z_bias; z3 += z_bias
        minx = max(0, int(math.floor(min(x1, x2, x3))))
        maxx = min(W - 1, int(math.ceil(max(x1, x2, x3))))
        miny = max(0, int(math.floor(min(y1, y2, y3))))
        maxy = min(H - 1, int(math.ceil(max(y1, y2, y3))))
        if minx > maxx or miny > maxy:
            return
        den = (y2 - y3) * (x1 - x3) + (x3 - x2) * (y1 - y3)
        if abs(den) < 1e-9:
            return
        inv = 1.0 / den
        a0 = (y2 - y3) * inv
        b0 = (x3 - x2) * inv
        a1 = (y3 - y1) * inv
        b1 = (x1 - x3) * inv
        r, g, b = rgb
        for py in range(miny, maxy + 1):
            pcy = py + 0.5
            px = minx + 0.5
            w0 = ((y2 - y3) * (px - x3) + (x3 - x2) * (pcy - y3)) * inv
            w1 = ((y3 - y1) * (px - x1) + (x1 - x3) * (pcy - y1)) * inv
            w2 = 1.0 - w0 - w1
            row = py * W
            for x in range(minx, maxx + 1):
                if w0 >= -1e-7 and w1 >= -1e-7 and w2 >= -1e-7:
                    z = w0 * z1 + w1 * z2 + w2 * z3
                    idx = row + x
                    if z > zbuf[idx]:
                        zbuf[idx] = z
                        o = idx * 3
                        buf[o] = r; buf[o + 1] = g; buf[o + 2] = b
                w0 += a0
                w1 += a1
                w2 = 1.0 - w0 - w1

    # 床面（低深度，后画的模型自然覆盖）
    bed_col = (28, 46, 55)
    b0, b1, b2, b3 = [scr(p) for p in bed_v]
    z_low = min(p[2] for p in bed_v) - 10.0
    fill_tri((b0[0], b0[1], z_low), (b1[0], b1[1], z_low), (b2[0], b2[1], z_low), bed_col)
    fill_tri((b0[0], b0[1], z_low), (b2[0], b2[1], z_low), (b3[0], b3[1], z_low), bed_col)

    # 网格线
    def line(x1, y1, x2, y2, rgb, z):
        steps = int(max(abs(x2 - x1), abs(y2 - y1))) + 1
        steps = min(steps, 1400)
        r, g, b = rgb
        for i in range(steps + 1):
            t = i / max(steps, 1)
            px = int(x1 + (x2 - x1) * t)
            py = int(y1 + (y2 - y1) * t)
            if 0 <= px < W and 0 <= py < H:
                idx = py * W + px
                if z > zbuf[idx]:
                    zbuf[idx] = z
                    o = idx * 3
                    buf[o] = r; buf[o + 1] = g; buf[o + 2] = b

    grid_col = (42, 64, 74)
    n_grid = 6
    for i in range(n_grid + 1):
        t = i / n_grid
        zline = z_low + 0.01
        # 沿 X 方向 / 沿 Y 方向
        p_a = view(bx - bed_half + 2 * bed_half * t, by - bed_half, zbed)
        p_b = view(bx - bed_half + 2 * bed_half * t, by + bed_half, zbed)
        q_a = view(bx - bed_half, by - bed_half + 2 * bed_half * t, zbed)
        q_b = view(bx + bed_half, by - bed_half + 2 * bed_half * t, zbed)
        for pa, pb in ((p_a, p_b), (q_a, q_b)):
            sa, sb = scr(pa), scr(pb)
            line(sa[0], sa[1], sb[0], sb[1], grid_col, zline)
    # 床边
    border = (62, 92, 104)
    for pa, pb in ((b0, b1), (b1, b2), (b2, b3), (b3, b0)):
        line(pa[0], pa[1], pb[0], pb[1], border, z_low + 0.02)

    # 光照方向（世界坐标；相机在 -Y/+Z 方向）
    lx, ly, lz = -0.38, -0.62, 0.69
    ll = math.sqrt(lx * lx + ly * ly + lz * lz)
    lx, ly, lz = lx / ll, ly / ll, lz / ll
    base = _parse_color(color)

    for (a, b, c), (pa, pb, pc) in zip(tris, proj):
        ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
        vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        mag = math.sqrt(nx * nx + ny * ny + nz * nz)
        if mag <= 1e-12:
            continue
        nx /= mag; ny /= mag; nz /= mag
        d = nx * lx + ny * ly + nz * lz
        if d < 0:
            d = -d * 0.55          # 背面暗一些，保证开口/单层面也可见
        shade = 0.42 + 0.62 * min(d, 1.0)
        shade = max(0.30, min(1.10, shade))
        col = (min(255, int(base[0] * shade)),
               min(255, int(base[1] * shade)),
               min(255, int(base[2] * shade)))
        sa, sb, sc = scr(pa), scr(pb), scr(pc)
        fill_tri(sa, sb, sc, col)

    out = out_dir / "preview.png"
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_png(out, W, H, buf)
    return out


def fallback_preview(model_path: str | Path, out_dir: str | Path, *,
                     color=None, size: int = SIZE) -> tuple[Path | None, str]:
    """切片 3mf 没缩略图时的兜底。返回 (preview.png, 来源)：

    来源：model_3mf（输入 3mf 自带缩略图）/ render（软件渲染）/ ""（失败）
    """
    src = Path(model_path)
    p = extract_model_png(src, out_dir)
    if p is not None:
        return p, "model_3mf"
    p = render_preview(src, out_dir, color=color, size=size)
    if p is not None:
        return p, "render"
    return None, ""
