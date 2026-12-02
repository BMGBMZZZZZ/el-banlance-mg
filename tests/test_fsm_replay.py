"""端到端：编译出的全年场景交给 fsm-mg 回放，必须跑完全程且电量逐项闭合。

需要 node ≥ 22 和 fsm-mg 检出（环境变量 FSM_MG_DIR，或与本仓库同级的 ../fsm-mg）。
设 ELB_REQUIRE_E2E=1 时缺环境算失败，不静默跳过。
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from elbalance.__main__ import compile_case
from elbalance.compile import verify

ROOT = Path(__file__).resolve().parent.parent
FSM = Path(os.environ.get("FSM_MG_DIR", ROOT.parent / "fsm-mg"))


def _need():
    why = None
    if not (FSM / "bin" / "fsm-mg.cjs").is_file():
        why = f"fsm-mg 未检出于 {FSM}"
    elif not shutil.which("node"):
        why = "缺少 node"
    if why:
        if os.environ.get("ELB_REQUIRE_E2E") == "1":
            pytest.fail(why + "（ELB_REQUIRE_E2E=1，不允许跳过）", pytrace=False)
        pytest.skip(why)


@pytest.mark.parametrize("name,outages", [("case.json", 3), ("case-stress.json", 4)])
def test_full_year_replay_completes_and_closes(name, outages, tmp_path):
    _need()
    report = compile_case(ROOT / "examples" / "year-synth" / name, tmp_path)
    proc = subprocess.run(["node", str(FSM / "bin" / "fsm-mg.cjs"), str(tmp_path / "scenario.json"),
                           "--output", str(tmp_path / "fsm.result.json")], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-2000:]
    result = json.loads((tmp_path / "fsm.result.json").read_text(encoding="utf-8"))
    res = verify(report, result)
    assert res["ok"], res
    assert res["physicalENSMWh"] == 0
    assert res["islandHours"]["fsm"] == pytest.approx(res["islandHours"]["host"])
    done = [t["rule"] for t in result["transitions"] if t["status"] == "committed"]
    assert done.count("M01") == done.count("M04") == outages
    assert done.count("U01") == done.count("U04") == done.count("U07") == outages
    assert not [t for t in result["transitions"] if t["status"] != "committed"]
    assert not result["findings"]


def test_island_start_full_year_replay(tmp_path):
    """v0.2 孤网起算：全年孤网（储能 + 光伏 + 柴发），回放跑完全程、电量闭合、没有并网时段。"""
    _need()
    report = compile_case(ROOT / "examples" / "year-synth" / "case-island.json", tmp_path)
    proc = subprocess.run(["node", str(FSM / "bin" / "fsm-mg.cjs"), str(tmp_path / "scenario.json"),
                           "--output", str(tmp_path / "fsm.result.json")], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-2000:]
    result = json.loads((tmp_path / "fsm.result.json").read_text(encoding="utf-8"))
    res = verify(report, result)
    assert res["ok"], res
    assert result["modeHours"]["I"] == pytest.approx(8760) and result["modeHours"].get("G", 0) == 0
    assert res["physicalENSMWh"] == 0 and not result["findings"]
    done = [t["rule"] for t in result["transitions"] if t["status"] == "committed"]
    assert "M01" not in done and done.count("U04") == 1
