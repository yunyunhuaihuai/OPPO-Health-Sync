#!/usr/bin/env python3
"""Configuration and shared utilities for Personal Health Connect Archive."""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

DEFAULT_BASE_DIR = "/srv/health"


class HealthPaths:
    def __init__(self, base_dir: Path):
        self.base = base_dir
        self.incoming = base_dir / "incoming"
        self.snapshots = base_dir / "snapshots"
        self.database = base_dir / "database"
        self.processed = base_dir / "processed"
        self.cloud = base_dir / "cloud"
        self.logs = base_dir / "logs"
        self.scripts = base_dir / "scripts"
        self.config = base_dir / "config"
        self.quarantine = base_dir / "quarantine"
        self.tmp = base_dir / "tmp"
        self.state = base_dir / "state"
        self.oppo = base_dir / "oppo"
        self.oppo_incoming = self.oppo / "incoming"
        self.oppo_processing = self.oppo / "processing"
        self.oppo_processed = self.oppo / "processed"
        self.oppo_failed = self.oppo / "failed"
        self.oppo_archive = self.oppo / "archive"

    def ensure_runtime_dirs(self) -> None:
        for d in (
            self.incoming,
            self.snapshots,
            self.database,
            self.processed,
            self.cloud,
            self.logs,
            self.quarantine,
            self.tmp,
            self.state,
            self.oppo,
            self.oppo_incoming,
            self.oppo_processing,
            self.oppo_processed,
            self.oppo_failed,
            self.oppo_archive,
        ):
            d.mkdir(parents=True, exist_ok=True)


def get_base_dir() -> Path:
    return Path(os.environ.get("HEALTH_BASE_DIR", DEFAULT_BASE_DIR)).resolve()


def load_config(base_dir: Optional[Path] = None) -> tuple[Dict[str, Any], HealthPaths]:
    base = base_dir or get_base_dir()
    paths = HealthPaths(base)
    cfg_path = paths.config / "health.json"
    default_cfg: Dict[str, Any] = {
        "base_dir": str(base),
        "timezone": "Asia/Shanghai",
        "webdav_local_url": "http://127.0.0.1:8090",
        "webdav_public_url": "https://health.example.invalid/",
        "ingest": {
            "stability_wait_sec": 15,
            "double_stat_delay_sec": 2,
            "max_zip_mb": 200,
            "max_uncompressed_mb": 1024,
            "max_record_drop_ratio": 0.5,
            "min_records_for_drop_guard": 100,
        },
        "retention": {
            "daily_keep": 7,
            "weekly_keep": 4,
            "monthly_keep": 12,
        },
        "monitoring": {
            "stale_warning_hours": 48,
        },
        "rclone": {
            "config_path": str(paths.config / "rclone.conf"),
            "drive_remote": "gdrive",
            "drive_root_dir": "Health",
            "crypt_remote": "gdrive-crypt",
            "max_retries": 3,
            "retry_delay_sec": 10,
        },
    }
    if cfg_path.exists():
        with cfg_path.open("r", encoding="utf-8") as f:
            loaded = json.load(f)
        for k, v in loaded.items():
            if isinstance(v, dict) and isinstance(default_cfg.get(k), dict):
                default_cfg[k].update(v)
            else:
                default_cfg[k] = v
    return default_cfg, paths


def load_enum_mappings(paths: HealthPaths) -> Dict[str, Any]:
    enum_path = paths.config / "enum_mappings.json"
    if enum_path.exists():
        with enum_path.open("r", encoding="utf-8") as f:
            return json.load(f)
    return {"_meta": {"verified_on_real_device": False}, "exercise_types": {}, "sleep_stages": {}, "segment_types": {}}


def load_oppo_mappings(paths: HealthPaths) -> Dict[str, Any]:
    mpath = paths.config / "oppo_mappings.json"
    if mpath.exists():
        with mpath.open("r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "strength_action_ids": {},
        "strength_weight_types": {},
        "sport_modes": {},
        "swim_types": {},
        "sleep_piece_types": {},
        "stress_states": {},
        "run_extra_fields": {},
        "pii_columns": ["ssoid", "device_unique_id", "data_client", "token", "user_info"],
    }


def get_logger(name: str, paths: HealthPaths, filename: str = "health-pipeline.log") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    paths.logs.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    fh = RotatingFileHandler(
        paths.logs / filename,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


def normalize_uuid(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, (bytes, bytearray)):
        if len(val) == 16:
            return str(uuid.UUID(bytes=bytes(val)))
        return bytes(val).hex()
    s = str(val).strip()
    return s if s else None


def normalize_epoch_ms(val: Any) -> Optional[int]:
    if val is None:
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return None
    if iv <= 0:
        return None
    # Detect seconds vs milliseconds vs microseconds vs nanoseconds
    if iv < 10**11:
        return iv * 1000
    if iv > 10**16:
        return iv // 1_000_000
    if iv > 10**13:
        return iv // 1000
    return iv


def normalize_zone_offset_seconds(val: Any) -> Optional[int]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        iv = int(val)
        # Valid UTC offsets are within [-18h, +18h] = [-64800, 64800]
        if -64800 <= iv <= 64800:
            return iv
        return None
    s = str(val).strip()
    if not s:
        return None
    if s in ("Z", "z"):
        return 0
    m = re.match(r"^([+-])(\d{2}):?(\d{2})(?::?(\d{2}))?$", s)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hh = int(m.group(2))
        mm = int(m.group(3))
        ss = int(m.group(4) or 0)
        return sign * (hh * 3600 + mm * 60 + ss)
    try:
        iv = int(s)
        if -64800 <= iv <= 64800:
            return iv
    except ValueError:
        pass
    return None


def format_zone_offset(offset_s: Optional[int]) -> str:
    if offset_s is None:
        return ""
    sign = "+" if offset_s >= 0 else "-"
    abs_s = abs(offset_s)
    hh = abs_s // 3600
    mm = (abs_s % 3600) // 60
    return f"{sign}{hh:02d}:{mm:02d}"


def ms_to_iso_tz(ms: Optional[int], tz_name: str = "Asia/Shanghai") -> str:
    if ms is None:
        return ""
    tz = ZoneInfo(tz_name)
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(tz).isoformat(timespec="seconds")


def ms_to_iso_utc(ms: Optional[int]) -> str:
    if ms is None:
        return ""
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ms_to_local_date(ms: Optional[int], tz_name: str = "Asia/Shanghai") -> str:
    if ms is None:
        return ""
    tz = ZoneInfo(tz_name)
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_local_iso(tz_name: str = "Asia/Shanghai") -> str:
    return datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds")


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def safe_filename_part(name: str, max_len: int = 40) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "_", name.strip())
    cleaned = cleaned.strip("_.")
    if not cleaned:
        cleaned = "其他运动"
    return cleaned[:max_len]
