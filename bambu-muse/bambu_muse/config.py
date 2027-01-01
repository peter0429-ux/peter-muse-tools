"""配置加载与初始化（零第三方依赖，JSON 配置）。"""
from __future__ import annotations

import copy
import json
import os
import secrets
from pathlib import Path

APP = "bambu-muse"

DEFAULTS = {
    "server": {
        "host": "0.0.0.0",
        "port": 8787,
        "token": "",
    },
    "studio": {
        # 留空 = 自动探测（PATH / AppImage / 解包的 squashfs-root / Flatpak / Windows 默认目录）
        "bin": "",
        # 留空 = 按二进制位置推断，需指向含 profiles/BBL 的 resources 目录
        "resources": "",
        # 每次传给 bambu-studio 的独立数据目录（留空 = 任务目录下 data/）
        "data_dir": "",
        # 用户自建预设目录（含 filament/ machine/ process/）；留空 = 自动探测
        # Linux: ~/.config/BambuStudio/user/<uid> 或 Flatpak 的 ~/.var/app/com.bambulab.BambuStudio/config/…
        "user_dir": "",
        "use_xvfb": True,
        "timeout_s": 420,
    },
    "engine": {
        # bambu-cloud-mcp 的检出目录（负责走拓竹云：上传、preflight、起打、状态、控制）
        "dir": "~/bambu-cloud-mcp",
        "entry": "dist/index.js",
        "enabled": True,
        "timeout_s": 240,
        "env": {},
    },
    "makerworld": {
        "region": "cn",  # 仅用于搜索和纯数字模型 ID，分享链接按域名判断
        "timeout_s": 30,
        "max_mb": 256,
        # 可选，只填授权文件路径。国际站留空时交给云引擎登录下载。
        "cn_token_file": "",
        "global_token_file": "",
    },
    "jobs_dir": "~/.local/share/bambu-muse/jobs",
    "default_printer": "x2d",
    "printers": {
        "x2d": {
            "label": "拓竹 X2D（双喷嘴）",
            "model": "X2D",
            # 云引擎里 add_printer 时的 id；留空 = 和这里的 key 相同
            "engine_id": "",
            # 你实际用的打印板（切片参数 curr_bed_type）。留空 = Studio 默认冷板，
            # 这时 PETG/ABS 等会报 "Filaments are not compatible with the plate type"。
            # 常见值：Textured PEI Plate / High Temp Plate / Cool Plate SuperTack
            "plate_type": "",
            # 外挂料盘（slot 254/255）参与自动匹配："auto"（默认）或 "off"（只用 AMS；显式指定 254/255 不受影响）
            "external_spool": "auto",
            "machine_preset": "Bambu Lab X2D 0.4 nozzle",
            "process_preset": "0.20mm Standard @BBL X2D",
            "filament_preset": "Bambu PLA Basic @BBL X2D 0.4 nozzle",
        },
        "a1": {
            "label": "拓竹 A1",
            "model": "A1",
            "engine_id": "",
            "plate_type": "",
            "external_spool": "auto",
            "machine_preset": "Bambu Lab A1 0.4 nozzle",
            "process_preset": "0.20mm Standard @BBL A1",
            "filament_preset": "Bambu PLA Basic @BBL A1",
        },
    },
    # 切片前同步打印机状态（云引擎 get_status）并按 AMS / 外挂料盘实际耗材核对
    "printer_sync": {
        "enabled": True,
        "engine_timeout_s": 25,
    },
    # 拓竹官方 wiki（wiki.bambulab.com）：切片/预检/起打/控制/状态时自动查一遍
    "wiki": {
        "enabled": True,
        "lang": "zh",
        "timeout_s": 10,
        "cache_days": 7,
        "max_pages": 2,
    },
}


class ConfigError(RuntimeError):
    pass


def config_path() -> Path:
    override = os.environ.get("BAMBU_MUSE_HOME")
    if override:
        return Path(override).expanduser() / "config.json"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / APP / "config.json"


def data_dir() -> Path:
    override = os.environ.get("BAMBU_MUSE_HOME")
    if override:
        return Path(override).expanduser() / "data"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / APP


def log_dir() -> Path:
    d = data_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _deep_merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def ensure_config() -> Path:
    """首次运行时写一份默认配置（自动生成 token，权限 600）。"""
    path = config_path()
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    cfg = copy.deepcopy(DEFAULTS)
    cfg["server"]["token"] = secrets.token_urlsafe(24)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def load_config(path: str | os.PathLike | None = None) -> dict:
    p = Path(path).expanduser() if path else config_path()
    if not p.exists():
        p = ensure_config()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ConfigError(f"配置文件解析失败：{p}：{exc}") from exc
    cfg = _deep_merge(DEFAULTS, raw)
    env_token = os.environ.get("BAMBU_MUSE_TOKEN")
    if env_token:
        cfg["server"]["token"] = env_token
    return cfg


def jobs_dir(cfg: dict) -> Path:
    d = Path(os.path.expanduser(str(cfg.get("jobs_dir") or DEFAULTS["jobs_dir"])))
    d.mkdir(parents=True, exist_ok=True)
    return d
