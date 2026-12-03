#!/usr/bin/env python3
"""生成自建更新源的发布文件：latest.json + 两个命名的 exe。

服务器目录结构::

    /var/www/credit-checkin/
    ├── latest.json                版本清单（程序优先读它）
    ├── CreditCheckin.exe          固定名（一键更新用）
    └── CreditCheckin-0.1.11.exe   带版本号（手动下载用）

用法::

    python scripts/publish_update.py \
        --base-url https://dl.example.com/credit-checkin \
        --notes "修复 Trae 到期显示"
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BEIJING = timezone(timedelta(hours=8))


def read_version() -> str:
    text = (ROOT / "checkin" / "__init__.py").read_text(encoding="utf-8")
    matched = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not matched:
        raise SystemExit("无法从 checkin/__init__.py 读取版本号")
    return matched.group(1)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    try:  # 避免 Windows 控制台 GBK 下打印中文报错
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="生成自建更新源发布文件")
    parser.add_argument("--exe", default=str(ROOT / "dist" / "CreditCheckin.exe"),
                        help="打包好的 exe（默认 dist/CreditCheckin.exe）")
    parser.add_argument("--version", default=None, help="版本号（默认读 checkin/__init__.py）")
    parser.add_argument("--base-url", required=True,
                        help="服务器上的更新目录，如 https://dl.example.com/credit-checkin")
    parser.add_argument("--notes", default="", help="更新说明（显示在面板上）")
    parser.add_argument("--out", default=str(ROOT / "dist" / "release"),
                        help="输出目录（默认 dist/release）")
    parser.add_argument("--dest", default="", help="额外复制到该目录（如已挂载的服务器目录）")
    args = parser.parse_args()

    exe = Path(args.exe)
    if not exe.is_file():
        raise SystemExit(f"找不到 exe：{exe}\n先运行 python -m PyInstaller ... 或 build.bat")
    version = (args.version or read_version()).lstrip("v")
    base = args.base_url.rstrip("/")
    if not base.startswith("https://"):
        print("警告：base_url 不是 https，程序会拒绝下载（防劫持）。", file=sys.stderr)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    versioned_name = f"CreditCheckin-{version}.exe"

    for name in ("CreditCheckin.exe", versioned_name):
        shutil.copy2(exe, out / name)

    digest = sha256_of(exe)
    manifest = {
        "version": version,
        "download_url": f"{base}/{versioned_name}",
        "sha256": digest,
        "size": exe.stat().st_size,
        "notes": args.notes,
        "release_url": f"{base}/",
        "published_at": datetime.now(BEIJING).isoformat(timespec="seconds"),
    }
    (out / "latest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.dest:
        dest = Path(args.dest)
        dest.mkdir(parents=True, exist_ok=True)
        for item in out.iterdir():
            if item.is_file():
                shutil.copy2(item, dest / item.name)
        print(f"已复制到 {dest}")

    print(f"版本    {version}")
    print(f"sha256  {digest}")
    print(f"大小    {exe.stat().st_size} 字节")
    print(f"输出    {out}")
    for item in sorted(out.iterdir()):
        if item.is_file():
            print(f"  - {item.name}")
    print()
    print("上传到服务器（按你的实际路径改）：")
    print(f"  rsync -av --delete \"{out}/\" user@your-server:/var/www/credit-checkin/")
    print()
    print('nginx 关键点：latest.json 必须禁缓存，否则用户永远读到旧清单：')
    print('  location = /credit-checkin/latest.json { add_header Cache-Control "no-store"; }')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
