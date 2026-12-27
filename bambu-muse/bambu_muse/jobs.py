"""任务（job）目录管理：sliding jobs/<id>/ 存放输入、配置、产物与元数据。"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import secrets
from pathlib import Path

from . import config as _config


def new_id(prefix: str = "job") -> str:
    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{prefix}-{ts}-{secrets.token_hex(2)}"


def safe_stem(name: str, fallback: str = "model") -> str:
    stem = Path(name).stem or fallback
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or fallback
    return stem[:48]


def job_dir(cfg: dict, job_id: str) -> Path:
    d = _config.jobs_dir(cfg) / job_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def save(cfg: dict, job: dict) -> dict:
    d = job_dir(cfg, job["job_id"])
    tmp = d / "job.json.tmp"
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, d / "job.json")
    return job


def load(cfg: dict, job_id: str) -> dict | None:
    p = _config.jobs_dir(cfg) / job_id / "job.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def list_jobs(cfg: dict, limit: int = 20) -> list[dict]:
    base = _config.jobs_dir(cfg)
    out: list[dict] = []
    for p in sorted(base.glob("*/job.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue
        if len(out) >= limit:
            break
    return out
