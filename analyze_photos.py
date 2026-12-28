#!/usr/bin/env python3
"""建立 InkTime 照片掃描／分析資料庫 Job，並由 Modern Worker 執行。"""

from __future__ import annotations

import argparse
from pathlib import Path

from inktime.app.bootstrap import bootstrap_services
from inktime.app.core.runtime_config import resolve_runtime_config
from inktime.app.workers.runner import WorkerRunner


def main() -> int:
    parser = argparse.ArgumentParser(description="建立 InkTime 照片掃描／分析背景工作")
    parser.add_argument("--scan", type=Path, help="先掃描指定照片資料夾")
    parser.add_argument("--all-libraries", action="store_true", help="指定 --scan 時仍分析所有照片庫")
    parser.add_argument("--library-name", default="主要照片庫")
    parser.add_argument(
        "--strategy", choices=["local", "low_cost", "high_quality", "smart_two_stage"], default=None
    )
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--budget", type=float, default=None)
    args = parser.parse_args()

    container = bootstrap_services(resolve_runtime_config(), role="worker")
    try:
        repository = container.job_repository
        service = container.job_service
        if args.scan:
            scan_id = repository.create_maintenance(
                kind="scan",
                name=f"掃描 {args.library_name}",
                settings={
                    "root_path": str(args.scan.expanduser().resolve()),
                    "library_name": args.library_name,
                    "build_thumbnails": True,
                },
                created_by="cli",
            )
            service.start(scan_id)
            WorkerRunner(container).run_once(only_job_id=scan_id)
            scan = repository.get(scan_id)
            if scan is None or scan["status"] != "completed":
                state = scan["status"] if scan else "missing"
                print(f"掃描工作尚未成功（{state}）：{scan_id}；已停止建立後續分析。")
                return 1
            print(f"掃描工作完成：{scan_id}")

        strategy = args.strategy or container.settings_repository.get("analysis.strategy")
        root = str(args.scan.expanduser().resolve()) if args.scan and not args.all_libraries else None
        print("分析範圍", root or "所有照片庫")
        job_id = service.create_analysis_job(
            library_root=root,
            name="CLI 照片分析",
            strategy=strategy,
            settings={},
            created_by="cli",
            budget_limit=args.budget,
            limit=args.limit,
        )
        service.start(job_id)
        print("已建立分析工作", job_id)
        WorkerRunner(container).run_once(only_job_id=job_id)
        job = repository.get(job_id)
        if job is None:
            return 1
        print(f"狀態：{job['status']}；完成 {job['completed_items']}；失敗 {job['failed_items']}")
        if job["status"] == "completed":
            return 0
        return 1 if job["status"] in {"failed", "cancelled", "completed_with_errors"} else 2
    finally:
        container.close()


if __name__ == "__main__":
    raise SystemExit(main())
