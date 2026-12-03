"""v0.3：一二级负荷备用（policy.shed.reserve）与步内复电（policy.shed.restoreWithinStep）。

算例沿用 test_v02 的三组负荷（CRIT 不切、X 一级、F 二级），η = 1，数字可手算；同一算例再交给 fsm-mg 回放，
核对账本闭合、切负荷与复电的时刻，以及每主步至多一次复电（fsm-mg 规则表 L02）。
"""

import pytest

from elbalance.compile import to_scenario, totals
from elbalance.dispatch import Dispatcher
from test_v02 import replay, small_case

H = {"CRIT": 0.0, "X": 2.0, "F": 2.0}


def reserve_case(within=True, **reserve):
    """孤网起算，E0 = 6 MWh（SOC 0.6），soc.shed = 0.2，下限 1 MWh，额定 4 MW；F 受保护 1 h。
    E_res = E_shed + 1 h × 2 MW / 1 = 2 + 2 = 4 MWh（SOC 0.4），复电门槛 4 + 0.01 × 10 = 4.1 MWh。"""
    case = small_case("I", shed={"restoreWithinStep": within,
                                 "reserve": {"protect": ["F"], "hours": 1, **reserve}})
    case["horizon"]["hours"] = 5
    case["fsm"]["config"]["storage"][0]["energyMWh"] = 6.0
    return case


PROFILE = [H | {"PV": 0.0}, H | {"PV": 0.0}, H | {"PV": 2.5}, H | {"PV": 6.0}, H | {"PV": 6.0}]


def test_reserve_parameters_are_derived_from_the_protected_peak():
    d = Dispatcher(reserve_case(), PROFILE).derived()
    r = d["reserve"]
    assert d["restoreWithinStep"] is True
    assert r["protectedMW"] == pytest.approx(2.0) and r["levelSoc"] == pytest.approx(0.2)
    assert r["energyMWh"] == pytest.approx(2.0) and r["soc"] == pytest.approx(0.4)
    assert r["restoreSoc"] == pytest.approx(0.41) and r["shedAtReserve"] is True


def test_reserve_shed_and_restore_inside_the_step(tmp_path):
    """手算：
    0～30 min：X + F = 4 MW 由储能供，E 6 → 4（备用点），在 30 min 发帧切 X（L01 capacity）；
    30～90 min：只供 F 2 MW，E 4 → 2，SOC 降到 soc.shed，fsm-mg 自动切 F（宿主不发帧）；第 1 h 起点
      试算复 X，提交时 E 2.83 < 4.1，不复；
    第 2 h：光伏 2.5 MW，先复深级 F（120 计时、125 提交），本步不再复电；E(180) = 2.2083 + 0.5 × 55/60 = 2.6667；
    第 3 h：光伏 6 MW，整点试算复 X 提交时 E = 3.0 < 4.1，不复；充 4 MW，E 在 180 + 60 × (4.1 − 2.6667)/4
      = 201.5 min 到门槛，宿主在该时刻切段发帧，201.5 计时、206.5 提交复 X。
    缺供：X 2 MW × (206.5 − 30) min = 5.8833 MWh；F 2 MW × 35 min = 1.1667 MWh；合计 7.05 MWh。"""
    case = reserve_case()
    segs, acts = Dispatcher(case, PROFILE).run()
    got = [(round(a.time, 6), a.kind, a.ids, a.reason) for a in acts]
    assert got == [(30.0, "SHED", ["X"], "reserve"), (90.0, "SOC_SHED", ["F"], None),
                   (120.0, "ARM", ["F"], None), (125.0, "LOAD_RESTORE", ["F"], None),
                   (201.5, "ARM", ["X"], None), (206.5, "LOAD_RESTORE", ["X"], None)]
    assert any(s.end == pytest.approx(30.0) and "RESERVE_REACHED" in s.flags for s in segs)
    assert any(s.start == pytest.approx(201.5) for s in segs)      # 到复电门槛时切段
    t = totals(segs, 10.0)
    assert t["loads"]["X"]["demandMWh"] - t["loads"]["X"]["servedMWh"] == pytest.approx(2 * 176.5 / 60)
    assert t["loads"]["F"]["demandMWh"] - t["loads"]["F"]["servedMWh"] == pytest.approx(2 * 35 / 60)
    assert t["shedMWh"] == pytest.approx(7.05)
    sc = to_scenario(case, segs, acts)
    tokens = [x["token"] for e in sc["events"] for x in e.get("actions", []) if x["rule"] == "L01"]
    assert tokens == ["SHED-RESERVE-X-30000"]
    result, res, proc = replay(case, segs, acts, tmp_path)
    assert res["ok"], (res, proc.stderr[-500:])
    assert res["findings"]["restoreArming"] == 2 and res["findings"]["other"] == []
    done = [(round(x["timeMin"], 6), x["rule"], x.get("ids"), (x.get("action") or {}).get("cause"))
            for x in result["transitions"] if x["status"] == "committed"]
    assert done == [(30.0, "L01", ["X"], "capacity"), (90.0, "L01", ["F"], "soc"),
                    (125.0, "L02", ["F"], None), (206.5, "L02", ["X"], None)]


def test_without_within_step_restore_waits_for_the_next_hour():
    """restoreWithinStep = false（v0.2 行为）：门槛在 201.5 min 到达，但只在整点复电，X 在 240 计时、245 提交。"""
    segs, acts = Dispatcher(reserve_case(within=False), PROFILE).run()
    x = [(a.time, a.kind) for a in acts if a.ids == ["X"] and a.kind in ("ARM", "LOAD_RESTORE")]
    assert x == [(240.0, "ARM"), (245.0, "LOAD_RESTORE")]
    assert not any(s.start == pytest.approx(201.5) for s in segs)
    t = totals(segs, 10.0)
    assert t["loads"]["X"]["demandMWh"] - t["loads"]["X"]["servedMWh"] == pytest.approx(2 * 215 / 60)


def test_at_most_one_restore_per_step(tmp_path):
    """第 2 h 光伏 6 MW：F 在 125 提交后，E 在 151.5 min 越过 X 的门槛，但本步已复电过一次（fsm-mg 每主步
    至多一个普通阶段），宿主不在本步切段、不复 X，到第 3 h 整点才复（180 计时、185 提交）。"""
    case = reserve_case()
    case["horizon"]["hours"] = 4
    prof = [H | {"PV": 0.0}, H | {"PV": 0.0}, H | {"PV": 6.0}, H | {"PV": 6.0}]
    segs, acts = Dispatcher(case, prof).run()
    rest = [(a.time, a.kind, a.ids) for a in acts if a.kind in ("ARM", "LOAD_RESTORE")]
    assert rest == [(120.0, "ARM", ["F"]), (125.0, "LOAD_RESTORE", ["F"]), (180.0, "ARM", ["X"]),
                    (185.0, "LOAD_RESTORE", ["X"])]
    assert not any(120 < s.start < 180 and s.start != pytest.approx(125.0) for s in segs)
    result, res, proc = replay(case, segs, acts, tmp_path)
    assert res["ok"] and res["findings"]["other"] == [], (res, proc.stderr[-500:])


def test_forecast_reserve_follows_the_next_hours(tmp_path):
    """basis = forecast：备用点 = soc.shed 能量 + 未来 1 h 保护组需求的积分（完全预测）。第 1 h 的 F 只有 1 MW。
    第 0 h 内 E_res(t) = 2 + [2 × (60 − t) + 1 × t]/60 = 4 − t/60，E(t) = 6 − 4t/60，两线在 40 min 相交（peak 时 30 min）：
    40 min 切 X，E = 3.3333；F 2 MW 放到 60 min，E = 2.6667；第 1 h F 1 MW 放到 soc.shed，100 min fsm-mg 自动切 F；
    第 2 h 125 min 复 F；第 3 h 门槛 2 + 2 + 0.1 = 4.1 MWh，与 peak 相同，201.5 计时、206.5 复 X。
    缺供：X 2 × 166.5/60 = 5.55 MWh；F 1 × 20/60 + 2 × 5/60 = 0.5 MWh。"""
    case = reserve_case(basis="forecast")
    prof = [H | {"PV": 0.0}, H | {"F": 1.0, "PV": 0.0}, H | {"PV": 2.5}, H | {"PV": 6.0}, H | {"PV": 6.0}]
    d = Dispatcher(case, prof)
    assert d.derived()["reserve"]["socRange"] == pytest.approx([0.3, 0.4])
    segs, acts = d.run()
    got = [(round(a.time, 6), a.kind, a.ids) for a in acts]
    assert got == [(40.0, "SHED", ["X"]), (100.0, "SOC_SHED", ["F"]), (120.0, "ARM", ["F"]),
                   (125.0, "LOAD_RESTORE", ["F"]), (201.5, "ARM", ["X"]), (206.5, "LOAD_RESTORE", ["X"])]
    t = totals(segs, 10.0)
    assert t["loads"]["X"]["demandMWh"] - t["loads"]["X"]["servedMWh"] == pytest.approx(5.55)
    assert t["loads"]["F"]["demandMWh"] - t["loads"]["F"]["servedMWh"] == pytest.approx(0.5)
    result, res, proc = replay(case, segs, acts, tmp_path)
    assert res["ok"] and res["findings"]["other"] == [], (res, proc.stderr[-500:])


def test_restore_gate_alone_does_not_hold_the_reserve():
    """shedAtReserve = false（只设复电门槛）：X 一直供到 SOC 降到 soc.shed（60 min，fsm-mg 自动切 X），
    F 随后放到放电下限才切（90 min）。一二级负荷没有得到 1 h 的备用：这是只设复电门槛的失效模式。"""
    segs, acts = Dispatcher(reserve_case(shedAtReserve=False), PROFILE).run()
    sheds = [(round(a.time, 4), a.kind, a.ids) for a in acts if a.kind in ("SHED", "SOC_SHED")]
    assert sheds[0] == (60.0, "SOC_SHED", ["X"]) and sheds[1][1:] == ("SHED", ["F"])
    assert sheds[1][0] == pytest.approx(90.0, abs=1e-3)


@pytest.mark.parametrize("reserve,msg", [
    ({"protect": ["X"], "hours": 1}, "级别"),
    ({"protect": ["F"], "hours": 5}, "超过储能上限"),
    ({"protect": ["Y"], "hours": 1}, "protect"),
    ({"protect": ["F"], "hours": 1, "basis": "mean"}, "basis"),
    ({"protect": ["F"], "hours": 0.5, "basis": "forecast"}, "整数倍"),
])
def test_invalid_reserve_is_rejected(reserve, msg):
    case = reserve_case()
    case["policy"]["shed"]["reserve"] = reserve
    with pytest.raises(ValueError, match=msg):
        Dispatcher(case, PROFILE)


def test_off_grid_project_without_pcc(tmp_path):
    """纯离网项目（projectType = off_grid）：没有并网点开关、不给 pccSwitchId；fsm-mg 要求 soc.bs 在放电下限与
    soc.shed 之间（黑启动预留）。宿主放电下限随之取 SOC_bs，本算例不触及，切负荷与复电时刻同上。"""
    case = reserve_case()
    cfg = case["fsm"]["config"]
    case["fsm"]["init"]["projectType"] = "off_grid"
    cfg.pop("pccSwitchId")
    cfg["switches"] = []
    cfg["soc"]["bs"] = 0.15
    segs, acts = Dispatcher(case, PROFILE).run()
    assert "pccSwitchId" not in to_scenario(case, segs, acts)["config"]
    result, res, proc = replay(case, segs, acts, tmp_path)
    assert res["ok"] and res["findings"]["other"] == [], (res, proc.stderr[-500:])
    done = [(round(x["timeMin"], 6), x["rule"], x.get("ids")) for x in result["transitions"] if x["status"] == "committed"]
    assert done == [(30.0, "L01", ["X"]), (90.0, "L01", ["F"]), (125.0, "L02", ["F"]), (206.5, "L02", ["X"])]
