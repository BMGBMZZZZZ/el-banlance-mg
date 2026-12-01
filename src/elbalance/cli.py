"""命令行入口：elbalance run / gen-profile。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import load_config
from .engine import simulate
from .metrics import format_summary, summarize
from .profiles import synthetic_profiles


def _outage(text: str) -> tuple[int, int]:
    start, _, length = text.partition(":")
    return int(start), int(length)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="elbalance", description="状态机驱动的风光储荷电力电量平衡测算")
    sub = ap.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="按配置运行测算")
    run.add_argument("config", help="YAML 配置文件")
    run.add_argument("-o", "--out", default="out", help="输出目录（默认 out/）")
    run.add_argument("--no-timeseries", action="store_true", help="不写逐步结果 CSV")

    gp = sub.add_parser("gen-profile", help="生成合成演示曲线（非工程数据）")
    gp.add_argument("path", help="输出 CSV 路径")
    gp.add_argument("--days", type=int, default=365)
    gp.add_argument("--dt-h", type=float, default=1.0)
    gp.add_argument("--seed", type=int, default=0)
    gp.add_argument("--outage", type=_outage, action="append", default=[],
                    metavar="START:LEN", help="电网停电窗口（步序号:步数），可重复")
    gp.add_argument("--aidc", action="store_true", help="附加 it_pu、ambient_c 列（it_cooling 模式用）")

    args = ap.parse_args(argv)
    if args.cmd == "gen-profile":
        df = synthetic_profiles(args.days, args.dt_h, args.seed, args.outage, aidc=args.aidc)
        Path(args.path).parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(args.path, index=False)
        print(f"已写入 {args.path}（{len(df)} 步）")
        return 0

    res = simulate(load_config(args.config))
    summary = summarize(res)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.no_timeseries:
        res.timeseries.to_csv(out / "timeseries.csv", index=False, float_format="%.6g")
        if res.segments is not None:  # 多分段步的逐段明细
            res.segments.to_csv(out / "segments.csv", index=False, float_format="%.6g")
        else:  # 不留下上一次运行的分段明细
            (out / "segments.csv").unlink(missing_ok=True)
    print(format_summary(summary))
    print(f"\n结果已写入 {out}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
