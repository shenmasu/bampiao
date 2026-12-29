from __future__ import annotations

import argparse
import asyncio
import json

from .config import WorkerConfig
from .worker import VideoWorker


async def _run(args: argparse.Namespace) -> int:
    worker = VideoWorker(WorkerConfig.from_env())
    try:
        if args.once:
            await worker.import_inbox()
            await worker.report_pool()
            await worker.run_once()
            return 0
        if args.report_pool:
            print(json.dumps(await worker.report_pool(), ensure_ascii=False))
            return 0
        await worker.run_forever()
        return 0
    finally:
        worker.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="半瓢 Muse 视频 Worker")
    parser.add_argument("--once", action="store_true", help="只跑一轮认领后退出")
    parser.add_argument("--report-pool", action="store_true", help="只上报一次号池")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args)))


if __name__ == "__main__":
    main()
