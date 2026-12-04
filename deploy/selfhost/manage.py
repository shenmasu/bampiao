#!/usr/bin/env python3
"""Small operator CLI for instance keys in a self-hosted deployment."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from image2_bampiao import config as cfg_mod, gateway  # noqa: E402


DATA = Path(__import__("os").environ.get("BAMPIAO_CLOUD_DATA") or "/data")
CONFIG = DATA / "config.toml"


def main() -> int:
    parser = argparse.ArgumentParser(description="Bampiao self-host tenant keys")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add-key")
    add.add_argument("name")
    add.add_argument("--daily", type=int, default=100)
    add.add_argument("--concurrency", type=int, default=2)
    sub.add_parser("list-keys")
    args = parser.parse_args()
    if not CONFIG.exists():
        raise SystemExit("实例尚未启动过：先运行 docker compose up -d")
    cfg = cfg_mod.load(CONFIG)
    if args.command == "add-key":
        record = gateway.add_key(
            cfg,
            args.name,
            daily=max(0, args.daily),
            concurrency=max(0, args.concurrency),
        )
        print(record["key"])
        return 0
    for record in gateway.list_keys(cfg):
        print("\t".join([
            str(record.get("id") or ""),
            str(record.get("name") or ""),
            "enabled" if record.get("enabled", True) else "disabled",
            str(record.get("daily_limit") or 0),
            str(record.get("concurrency") or 0),
        ]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
