"""v0.2：购电上限硬约束、动用备用 SOC、分级切负荷与复电、孤网起算。

算例是三小时的小型合成算例，η = 1，数字可手算；同一算例再交给 fsm-mg 回放，核对账本闭合、
切负荷与复电的时刻，以及 fsm-mg 自己判定的 SOC_shed 下穿时刻与宿主一致。
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from elbalance.compile import to_scenario, totals, verify
from elbalance.dispatch import EPS_MWH, Dispatcher

ROOT = Path(__file__).resolve().parent.parent
FSM = Path(os.environ.get("FSM_MG_DIR", ROOT.parent / "fsm-mg"))


def small_case(mode="G", **policy):
    """单储能 10 MWh（SOC 基准），η = 1，额定 4 MW；三组负荷：CRIT 不切、X 一级、F 二级。"""
    grid = mode == "G"
    cfg = {
        "reference": {"kind": "grid", "id": "PCC"} if grid else {"kind": "ess", "id": "ESS"},
        "pccSwitchId": "PCC", "switches": [{"id": "PCC", "closed": grid}],
        "sources": [{"id": "ESS", "kind": "ess", "online": True}, {"id": "PV", "kind": "pv", "online": True}],
        "storage": [{"id": "ESS", "baseMWh": 10.0, "energyMWh": 4.0, "minMWh": 1.0, "maxMWh": 10.0,
                     "chargeEfficiency": 1.0, "dischargeEfficiency": 1.0, "chargeMaxMW": 4.0, "dischargeMaxMW": 4.0}],
        "soc": {"ids": ["ESS"], "bs": None, "shed": 0.2, "start": None, "delta": 0.01},
        "units": [],
        "loads": [{"id": "CRIT", "stage": "never", "served": True}, {"id": "X", "stage": 1, "served": True},
                  {"id": "F", "stage": 2, "served": True}],
        "restMs": 300000, "autoShedPermitted": True,
    }
    if grid:
        cfg["pcc"] = {"maxImportMW": 5.0, "maxExportMW": 0.0}   # fsm-mg 独立核对并网点限值
    return {
        "schema": "dispatch-case.v1", "id": f"small-{mode}", "dataClass": "synthetic",
        "horizon": {"hours": 3, "stepMin": 60}, "profiles": {"file": "-"},
        "fsm": {"islandId": "SMALL", "init": {"projectType": "grid_tied", "initialMode": mode, "approved": True},
                "config": cfg},
        "policy": {"storage": {"chargeHours": [], "dischargeHours": [[0, 24]], "gridReserveSoc": 0.3},
                   "pcc": {"maxImportMW": 5.0, "maxExportMW": 0.0, **policy.pop("pcc", {})},
                   "island": {}, **policy},
        "outages": [],
    }


def replay(case, segs, acts, tmp_path):
    why = None
    if not (FSM / "bin" / "fsm-mg.cjs").is_file():
        why = f"fsm-mg 未检出于 {FSM}"
    elif not shutil.which("node"):
        why = "缺少 node"
    if why:
        if os.environ.get("ELB_REQUIRE_E2E") == "1":
            pytest.fail(why + "（ELB_REQUIRE_E2E=1，不允许跳过）", pytrace=False)
        pytest.skip(why)
    (tmp_path / "scenario.json").write_text(json.dumps(to_scenario(case, segs, acts), ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run(["node", str(FSM / "bin" / "fsm-mg.cjs"), str(tmp_path / "scenario.json"),
                           "--output", str(tmp_path / "fsm.result.json")], capture_output=True, text=True)
    result = json.loads((tmp_path / "fsm.result.json").read_text(encoding="utf-8"))
    report = {"horizon": case["horizon"], "totals": totals(segs, 10.0)}
    return result, verify(report, result), proc


GRID_PROFILE = [{"CRIT": 3.0, "X": 2.0, "F": 2.0, "PV": 0.0},
                {"CRIT": 3.0, "X": 2.0, "F": 2.0, "PV": 0.0},
                {"CRIT": 3.0, "X": 2.0, "F": 2.0, "PV": 4.0}]


def test_hard_import_cap_uses_the_reserve_then_sheds_and_restores(tmp_path):
    """手算（购电上限 5 MW，并网预留 SOC 0.3 = 3 MWh，放电下限 1 MWh）：
    第 0 h：负荷 7 MW，放到预留只够 1 MWh → 下网 6 MW 越限；动用备用 SOC，放电 2 MW（E 4 → 2），下网 5 MW。
    第 1 h：E = 2，备用只剩 1 MWh，放 1 MW 仍下网 6 MW → 切一级 X（2 MW），下网 5 MW，储能不放电。
    第 2 h：光伏 4 MW，恢复 X 后下网 3 MW 不越限 → 60 + 60 min 发计时 L02，restMs = 5 min 后提交。
    缺供 = 2 MW × (1 h + 5 min) = 2.1667 MWh。"""
    case = small_case()
    segs, acts = Dispatcher(case, GRID_PROFILE).run()
    assert [(a.time, a.kind, a.ids) for a in acts] == [(60.0, "SHED", ["X"]), (120.0, "ARM", ["X"]),
                                                       (125.0, "LOAD_RESTORE", ["X"])]
    h0 = segs[0]
    assert {"IMPORT_CAP_BINDING", "RESERVE_USED"} <= set(h0.flags)
    assert h0.ess == pytest.approx(2.0) and h0.grid == pytest.approx(5.0) and h0.energy_end == pytest.approx(2.0)
    h1 = segs[1]
    assert h1.served["X"] == 0 and h1.ess == pytest.approx(0.0) and h1.grid == pytest.approx(5.0)
    assert all(s.grid <= 5.0 + 1e-9 for s in segs)
    t = totals(segs, 10.0)
    assert t["shedMWh"] == pytest.approx(2.0 * (1 + 5 / 60))
    assert t["reserveUsedHours"] == 1.0 and t["shedHours"] == pytest.approx(1 + 5 / 60)
    assert t["minSoc"] == pytest.approx(0.2)
    result, res, proc = replay(case, segs, acts, tmp_path)
    assert res["ok"], (res, proc.stderr[-500:])
    assert res["findings"]["restoreArming"] == 1 and res["findings"]["other"] == []   # 无 PCC_IMPORT_LIMIT_EXCEEDED
    done = [(t["timeMin"], t["rule"], t.get("ids")) for t in result["transitions"] if t["status"] == "committed"]
    assert done == [(60.0, "L01", ["X"]), (125.0, "L02", ["X"])]


def test_soft_import_cap_only_flags(tmp_path):
    """policy.pcc.importLimit = soft 时回到 v0.1：不动用备用、不切负荷，只记越限。"""
    case = small_case(pcc={"importLimit": "soft"})
    case["fsm"]["config"].pop("pcc")
    segs, acts = Dispatcher(case, GRID_PROFILE).run()
    assert not acts
    assert "IMPORT_LIMIT_EXCEEDED" in segs[0].flags and segs[0].grid == pytest.approx(7.0 - (1.0 - EPS_MWH))


ISLAND_PROFILE = [{"CRIT": 0.0, "X": 2.0, "F": 2.0, "PV": 0.0},
                  {"CRIT": 0.0, "X": 2.0, "F": 2.0, "PV": 3.0},
                  {"CRIT": 0.0, "X": 2.0, "F": 2.0, "PV": 5.0}]


def test_island_start_sheds_at_soc_shed_and_at_the_floor_then_restores(tmp_path):
    """孤网起算，E0 = 3 MWh（SOC 0.3），soc.shed = 0.2，下限 1 MWh，η = 1。手算：
    0～15 min：负荷 4 MW 全由储能供，E 3 → 2，SOC 降到 0.2，fsm-mg 自动切一级 X（宿主不发帧）；
    15～45 min：F 2 MW，E 2 → 1（留 1 Wh 余量），宿主在 45 min 发帧切二级 F；
    第 1 h：光伏 3 MW ≥ F，先复深级 F（60 计时、65 提交）；第 2 h：光伏 5 MW ≥ 4 MW，复 X（X 无保持时间，120、125）。"""
    case = small_case("I")
    case["fsm"]["config"]["storage"][0]["energyMWh"] = 3.0
    segs, acts = Dispatcher(case, ISLAND_PROFILE).run()
    kinds = [(round(a.time, 6), a.kind, a.ids) for a in acts]
    assert kinds == [(15.0, "SOC_SHED", ["X"]), (round(45.0 - 60 * EPS_MWH / 2, 6), "SHED", ["F"]),
                     (60.0, "ARM", ["F"]), (65.0, "LOAD_RESTORE", ["F"]), (120.0, "ARM", ["X"]),
                     (125.0, "LOAD_RESTORE", ["X"])]
    assert segs[0].end == pytest.approx(15.0) and "NO_FRAME" in segs[1].flags
    assert min(s.energy_end for s in segs) == pytest.approx(1.0 + EPS_MWH)
    sc = to_scenario(case, segs, acts)
    assert not any(e["timeMin"] == pytest.approx(15.0) for e in sc["events"])   # 自动切负荷的时刻不发帧
    result, res, proc = replay(case, segs, acts, tmp_path)
    assert res["ok"], (res, proc.stderr[-500:])
    assert res["findings"]["restoreArming"] == 2 and res["findings"]["other"] == []
    done = [(round(t["timeMin"], 6), t["rule"], t.get("ids"), (t.get("action") or {}).get("cause"))
            for t in result["transitions"] if t["status"] == "committed"]
    assert done[0] == (15.0, "L01", ["X"], "soc")       # fsm-mg 自己算出的下穿时刻与宿主一致
    assert done[1][1:] == ("L01", ["F"], "capacity")
    assert [d[:3] for d in done[2:]] == [(65.0, "L02", ["F"]), (125.0, "L02", ["X"])]
    assert result["totals"]["physicalENSMWh"] == pytest.approx(res["rows"]["physicalENSMWh"]["host"], abs=1e-9)


def test_restore_waits_for_hold_time_and_soc(tmp_path):
    """有保持时间的组：保持 10 min 后才发计时 L02；孤网中恢复后仍须放电时 SOC 须不低于 restoreIslandSoc。"""
    case = small_case("I", shed={"restoreIslandSoc": 0.5})
    case["fsm"]["config"]["storage"][0]["energyMWh"] = 3.0
    case["fsm"]["config"]["loads"][1]["restoreHoldMin"] = 10
    prof = [dict(ISLAND_PROFILE[0]), {"CRIT": 0.0, "X": 2.0, "F": 2.0, "PV": 3.0},
            {"CRIT": 0.0, "X": 2.0, "F": 2.0, "PV": 3.5}]
    segs, acts = Dispatcher(case, prof).run()
    # 第 2 h：恢复 X 后负荷 4 MW > 光伏 3.5 MW 须放电，而 SOC 约 0.15 < 0.5 → 不复 X
    assert [a.kind for a in acts if a.time >= 120] == []
    case["policy"]["shed"]["restoreIslandSoc"] = 0.1
    segs, acts = Dispatcher(case, prof).run()
    arm = [a for a in acts if a.kind in ("ARM", "LOAD_RESTORE") and a.ids == ["X"]]
    assert [(a.time, a.kind, a.hold) for a in arm] == [(130.0, "ARM", 10.0), (135.0, "LOAD_RESTORE", 15.0)]
    ev = [x for e in to_scenario(case, segs, acts)["events"] for x in e.get("actions", []) if x["rule"] == "L02"]
    assert ev[-1]["restoreEvidence"]["holdMin"] == 15.0
    result, res, proc = replay(case, segs, acts, tmp_path)
    assert res["ok"] and res["findings"]["other"] == [], (res, proc.stderr[-500:])


@pytest.mark.parametrize("patch,msg", [
    ({"outages": [{"id": "W", "startMin": 30, "endMin": 60}]}, "孤网起算"),
    ({"fsm.init.projectType": "off_grid", "fsm.init.initialMode": "G"}, "纯离网"),
    ({"fsm.config.restMs": None}, "restMs"),
    ({"fsm.config.reference": {"kind": "grid", "id": "PCC"}}, "参考源"),
])
def test_invalid_cases_are_rejected(patch, msg):
    case = small_case("I")
    for k, v in patch.items():
        node, *path = k.split(".")
        if not path:
            case[node] = v
            continue
        obj = case[node]
        for p in path[:-1]:
            obj = obj[p]
        if v is None:
            obj.pop(path[-1])
        else:
            obj[path[-1]] = v
    with pytest.raises(ValueError, match=msg):
        Dispatcher(case, ISLAND_PROFILE)
