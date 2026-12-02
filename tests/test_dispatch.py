"""调度核心的单元测试：能量边界、功率平衡、限值处置和手算验算。"""

import json
from pathlib import Path

import pytest

from elbalance.__main__ import read_profile
from elbalance.compile import to_scenario, totals
from elbalance.dispatch import EPS_MWH, Dispatcher

EX = Path(__file__).resolve().parent.parent / "examples" / "year-synth"


def load(name="case.json", hours=None):
    case = json.loads((EX / name).read_text(encoding="utf-8"))
    if hours:
        case["horizon"]["hours"] = hours
        case["outages"] = [o for o in case.get("outages", []) if o["endMin"] < hours * 60 - 60]
    prof = read_profile(EX / case["profiles"]["file"], case["horizon"]["hours"], case["horizon"]["stepMin"],
                        case["profiles"].get("modifiers"))
    return case, prof


@pytest.mark.parametrize("name", ["case.json", "case-stress.json"])
def test_energy_stays_within_bounds_and_power_balances(name):
    case, prof = load(name)
    segs, _ = Dispatcher(case, prof).run()
    st = case["fsm"]["config"]["storage"][0]
    for s in segs:
        assert st["minMWh"] - 1e-9 <= s.energy_end <= st["maxMWh"] + 1e-12
        assert -st["chargeMaxMW"] - 1e-12 <= s.ess <= st["dischargeMaxMW"] + 1e-12
        # 有功平衡：负荷 = 新能源 + 储能 + 柴发 + 电网
        assert abs(sum(s.demand.values()) - sum(s.pv.values()) - s.ess - s.dg - s.grid) < 1e-9
        assert s.mode == "G" or s.grid == 0.0
    assert segs[-1].end == case["horizon"]["hours"] * 60
    assert all(a.end == b.start for a, b in zip(segs, segs[1:]))


def test_hand_check_charge_truncation():
    """手算：E = 0.6 MWh，E_max = 1.0，η_ch = 0.95，1 h 段 → 充电功率上限 (1.0 − 0.6)/(0.95 × 1) = 0.4211 MW。"""
    case, prof = load(hours=24)
    d = Dispatcher(case, prof)
    assert d._limit(-0.45, 0.6, 60.0, d.e_reserve) == pytest.approx(-(0.4 - EPS_MWH) / 0.95, abs=1e-12)
    assert d._energy_after(0.6, -0.4 / 0.95, 60.0) == pytest.approx(1.0)
    # 放电：留 0.6 的并网预留，E = 0.8 → 上限 (0.8 − 0.6) × 0.95 / 1 = 0.19 MW
    assert d._limit(1.5, 0.8, 60.0, d.e_reserve) == pytest.approx((0.2 - EPS_MWH) * 0.95, abs=1e-12)


def test_hand_check_soc_start_crossing():
    """手算：孤网净负荷 1.248065 MW，E 从 1.0 降到 0.5（soc.start）需 0.5 × 0.95 / 1.248065 × 60 = 22.835 min。"""
    case, prof = load("case-stress.json")
    segs, acts = Dispatcher(case, prof).run()
    cut = next(s for s in segs if s.start == 291900.0)
    assert cut.end - cut.start == pytest.approx((1.0 - EPS_MWH - 0.5) * 0.95 / 1.248065 * 60, abs=1e-6)
    u02 = next(a for a in acts if a.kind == "U02" and a.time > 291900)
    assert u02.time == 291925.0   # 22.835 + 启动 2 min，向上取到 0.5 min 网格


def test_export_limit_curtails_renewables():
    case, prof = load(hours=48)
    for row in prof:
        row["PV1"] *= 6.0          # 人为放大光伏，使其超过负荷
    segs, _ = Dispatcher(case, prof).run()
    assert all(s.grid >= -1e-9 for s in segs)            # maxExportMW = 0
    t = totals(segs)
    assert t["curtailedMWh"] > 0 and t["curtailedHours"] > 0
    assert t["renewableAvailableMWh"] == pytest.approx(t["renewableMWh"] + t["curtailedMWh"])


def test_modifier_scales_only_its_window():
    case, _ = load("case-stress.json")
    base = read_profile(EX / "profiles.csv", 8760, 60)
    mod = read_profile(EX / "profiles.csv", 8760, 60, case["profiles"]["modifiers"])
    assert mod[4810]["PV1"] == pytest.approx(base[4810]["PV1"] * 0.15)
    assert mod[4799] == base[4799] and mod[4968] == base[4968]
    assert mod[4810]["LOAD_CRIT"] == base[4810]["LOAD_CRIT"]


def test_scenario_frames_are_unique_and_ordered():
    case, prof = load()
    segs, acts = Dispatcher(case, prof).run()
    scen = to_scenario(case, segs, acts)
    times = [e["timeMin"] for e in scen["events"]]
    assert times == sorted(times) and len(times) == len(set(times))
    assert len({e["id"] for e in scen["events"]}) == len(times)
    loss = next(e for e in scen["events"] if e.get("facts", {}).get("gridLost"))
    assert {s["id"] for s in loss["transferEvidence"]["sources"]} == {"ESS1", "PV1"}


def test_profiles_csv_matches_generator(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("mk", EX / "make_profiles.py")
    mk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mk)
    rows = list(mk.rows())
    disk = read_profile(EX / "profiles.csv", 8760, 60)
    assert rows == disk
