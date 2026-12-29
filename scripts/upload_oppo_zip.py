#!/usr/bin/env python3
"""Windows/Linux CLI uploader for OPPO Health export ZIP/CSV files.

Submits a local ZIP/CSV to https://health.example.invalid/oppo/api/upload using HTTP Basic Auth.
Never prints passwords or credentials.

Usage:
    python upload_oppo_zip.py <path_to_zip> --user <username>
    # Or set HEALTH_WEBDAV_USER and HEALTH_WEBDAV_PASSWORD environment variables
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_URL = "https://health.example.invalid/oppo/api/upload"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description="Upload OPPO Health export ZIP/CSV to HealthBridge server")
    ap.add_argument("file", type=Path, help="Local .zip or .csv file to upload")
    ap.add_argument("--url", default=os.environ.get("HEALTH_OPPO_UPLOAD_URL", DEFAULT_URL))
    ap.add_argument("--user", default=os.environ.get("HEALTH_WEBDAV_USER", ""))
    ap.add_argument("--password", default=os.environ.get("HEALTH_WEBDAV_PASSWORD", ""))
    ap.add_argument("--no-upload", action="store_true", help="Skip Google Drive sync after server import")
    args = ap.parse_args()

    fp = args.file.expanduser().resolve()
    if not fp.is_file():
        print(f"[ERROR] 文件不存在: {fp}", file=sys.stderr)
        return 1
    if fp.suffix.lower() not in (".zip", ".csv"):
        print(f"[ERROR] 仅支持 .zip 或 .csv 文件: {fp.name}", file=sys.stderr)
        return 1

    user = args.user or input("用户名: ").strip()
    pwd = args.password or getpass.getpass("密码: ")
    if not user or not pwd:
        print("[ERROR] 用户名和密码不能为空", file=sys.stderr)
        return 1

    size_mb = fp.stat().st_size / (1024 * 1024)
    digest = sha256_file(fp)
    print(f"[INFO] 准备上传: {fp.name} ({size_mb:.2f} MB, SHA-256={digest[:16]}...)")

    url = args.url
    if args.no_upload:
        url += ("&" if "?" in url else "?") + "no_upload=1"

    auth = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
    data = fp.read_bytes()
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(data)),
            "X-Filename": fp.name,
            "User-Agent": "HealthBridge-OPPO-CLI/2.0",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            res = json.loads(body)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("status") in ("success", "partial", "duplicate") else 1
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(f"[ERROR] HTTP {exc.code}: {body}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[ERROR] 上传失败: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
