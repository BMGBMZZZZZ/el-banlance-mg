"""命令行：

    python -m elbalance compile <case.json> --out <目录>      生成 fsm-mg 场景、分段表和调度报告
    python -m elbalance verify <dispatch.report.json> <fsm 结果.json>   与 fsm-mg 账本核对
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

from . import __version__
from .compile import to_scenario, totals, verify
from .dispatch import Dispatcher


def read_profile(path: Path, hours: int, step_min: float, modifiers: list[dict] | None = None) -> list[dict]:
    """读逐步曲线（MW）。modifiers 用来叠加压力场景：在 [startHour, endHour) 内把指定列乘以系数。"""
    with open(path, newline="", encoding="utf-8") as fh:
        rows = [{k: float(v) for k, v in r.items()} for r in csv.DictReader(fh)]
    need = int(hours * 60 / step_min)
    if len(rows) < need:
        raise ValueError(f"曲线只有 {len(rows)} 行，时长需要 {need} 行")
    rows = rows[:need]
    for m in modifiers or []:
        unknown = set(m["factors"]) - set(rows[0])
        if unknown:
            raise ValueError(f"压力场景 {m.get('id')} 引用了曲线里没有的列：{sorted(unknown)}")
        for i in range(int(m["startHour"] * 60 / step_min), min(need, int(m["endHour"] * 60 / step_min))):
            for col, k in m["factors"].items():
                rows[i][col] *= k
    return rows


def compile_case(case_path: Path, out: Path) -> dict:
    case = json.loads(case_path.read_text(encoding="utf-8"))
    if case.get("schema") != "dispatch-case.v1":
        raise ValueError("case.schema 须为 dispatch-case.v1")
    prof = read_profile(case_path.parent / case["profiles"]["file"], case["horizon"]["hours"], case["horizon"]["stepMin"],
                        case["profiles"].get("modifiers"))
    disp = Dispatcher(case, prof)
    segs, acts = disp.run()
    out.mkdir(parents=True, exist_ok=True)
    (out / "scenario.json").write_text(json.dumps(to_scenario(case, segs, acts), ensure_ascii=False), encoding="utf-8")
    with open(out / "dispatch.segments.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["startMin", "endMin", "mode", "demandMW", "servedMW", "shedGroups", "renewableAvailableMW",
                    "renewableMW", "storageMW", "dieselMW", "gridMW", "energyEndMWh", "flags"])
        for s in segs:
            shed = [g for g, v in s.served.items() if v == 0.0 and s.demand[g] > 0]
            w.writerow([s.start, s.end, s.mode, sum(s.demand.values()), sum(s.served.values()), "|".join(shed),
                        sum(s.pv_avail.values()), sum(s.pv.values()), s.ess, s.dg, s.grid, s.energy_end,
                        "|".join(f for f in s.flags if f not in ("NO_FRAME", "SOC_START_SPLIT"))])
    report = {"schema": "dispatch-report.v1", "producer": f"el-banlance-mg {__version__}", "caseId": case["id"],
              "dataClass": case.get("dataClass"), "horizon": case["horizon"], "segments": len(segs),
              "initialMode": case["fsm"]["init"].get("initialMode", "G"),
              "totals": totals(segs, case["fsm"]["config"]["storage"][0]["baseMWh"]),
              "outages": [{"id": o["id"], "startMin": o["startMin"], "endMin": o["endMin"]} for o in case.get("outages", [])],
              "derived": disp.derived(),
              "actions": [{"timeMin": a.time, "kind": a.kind, "outage": a.outage, "ids": a.ids,
                           **({"reason": a.reason} if a.reason else {})} for a in acts],
              "flags": sorted({f for s in segs for f in s.flags} - {"NO_FRAME", "SOC_START_SPLIT"})}
    (out / "dispatch.report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m elbalance", description="微电网闭环调度宿主")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compile", help="生成 fsm-mg 场景和调度报告")
    c.add_argument("case", type=Path)
    c.add_argument("--out", type=Path, required=True)
    v = sub.add_parser("verify", help="调度汇总与 fsm-mg 账本核对")
    v.add_argument("report", type=Path)
    v.add_argument("result", type=Path)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "compile":
            rep = compile_case(a.case, a.out)
            print(json.dumps({"segments": rep["segments"], "totals": rep["totals"], "flags": rep["flags"]},
                             ensure_ascii=False, indent=1))
            return 0
        res = verify(json.loads(a.report.read_text(encoding="utf-8")), json.loads(a.result.read_text(encoding="utf-8")))
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if res["ok"] else 3
    except (ValueError, KeyError, OSError) as ex:
        print(f"error: {type(ex).__name__}: {ex}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
