"""v0.2：预测、步内分段、IT/制冷分开建模、UPS。算例编号与 README 第 8 节对应，数字均可手算复核。"""
import copy

import numpy as np
import pandas as pd
import pytest

from elbalance import Directive, simulate, summarize
from elbalance.config import config_from_dict
from elbalance.profiles import synthetic_profiles

A = pytest.approx
BESS = {"e_rated_kwh": 100, "p_charge_max_kw": 50, "p_discharge_max_kw": 50,
        "eta_charge": 0.9, "eta_discharge": 0.9, "soc_min": 0.1, "soc_max": 0.9, "soc_init": 0.5}


def hand_cfg(**over):
    raw = {"name": "hand", "time": {"dt_h": 1.0}, "bess": dict(BESS),
           "grid": {"import_limit_kw": 100, "export_limit_kw": 0}}
    raw.update(over)
    return config_from_dict(raw)


HAND = pd.DataFrame({"pv_kw": [150, 0, 20, 100], "load_kw": [100, 60, 100, 100], "grid_available": [1, 1, 0, 1]})


class Recorder:
    def __init__(self):
        self.seen = []

    def step(self, obs):
        self.seen.append(obs.as_dict()["forecast"])
        return {"state": "X"}


# ---------------------------------------------------------------- 预测

def test_F1_forecast_window_contents():
    rec = Recorder()
    simulate(hand_cfg(forecast={"horizon_h": 2, "grid": "perfect"}), HAND, rec)
    assert [f["pv_avail_kw"] for f in rec.seen] == [[0, 20], [20, 100], [100], []]
    assert [f["load_demand_kw"] for f in rec.seen] == [[60, 100], [100, 100], [100], []]
    assert [f["grid_available"] for f in rec.seen] == [[True, False], [False, True], [True], []]
    assert all(type(v) is list for f in rec.seen for v in f.values())  # 纯 Python 列表

    rec = Recorder()  # 默认不给电网预测；未启用时为空 dict
    simulate(hand_cfg(forecast={"horizon_h": 1}), HAND, rec)
    assert "grid_available" not in rec.seen[0]
    rec = Recorder()
    simulate(hand_cfg(), HAND, rec)
    assert rec.seen == [{}] * 4


def test_F1_forecast_columns_and_persistence():
    rec = Recorder()
    data = HAND.assign(fc_pv_kw=[140, 10, 30, 90], fc_load_kw=[100, 70, 100, 100], price=[1, 2, 3, 4])
    res = simulate(hand_cfg(forecast={"horizon_h": 2, "source": "columns", "signals": ["price"]}), data, rec)
    assert rec.seen[0]["pv_avail_kw"] == [10, 30] and rec.seen[0]["signals"] == {"price": [2, 3]}
    mae = summarize(res)["forecast"]["mae_kw"]
    assert mae["pv_avail_kw"] == A(10) and mae["load_demand_kw"] == A(2.5)
    with pytest.raises(ValueError):  # columns 来源缺列时不回退
        simulate(hand_cfg(forecast={"horizon_h": 2, "source": "columns"}), data.drop(columns="fc_load_kw"), rec)
    with pytest.raises(ValueError):
        simulate(hand_cfg(forecast={"horizon_h": 2, "signals": ["nope"]}), HAND, rec)
    with pytest.raises(ValueError):  # 须为步长整数倍
        simulate(hand_cfg(forecast={"horizon_h": 1.5}), HAND, rec)

    d6 = pd.DataFrame({"pv_kw": [0, 10, 20, 30, 40, 50], "load_kw": [1.0] * 6})
    rec = Recorder()
    simulate(hand_cfg(forecast={"horizon_h": 3, "source": "persistence", "persistence_lag_h": 2}), d6, rec)
    assert [f["pv_avail_kw"] for f in rec.seen] == [[0, 0, 0], [0, 10, 0], [10, 20, 10], [20, 30], [30], []]
    rec = Recorder()
    simulate(hand_cfg(forecast={"horizon_h": 3, "source": "persistence", "persistence_lag_h": 0}), d6, rec)
    assert rec.seen[1]["pv_avail_kw"] == [10, 10, 10]


def test_F2_precharge_before_forecast_outage():
    class Pre:
        def step(self, obs):
            if not obs.grid_available:
                return {"state": "ISLAND", "grid_connected": False}
            if False in obs.forecast["grid_available"]:
                return {"state": "PRECHARGE", "bess_mode": "setpoint", "bess_setpoint_kw": -50,
                        "allow_grid_charge": True}
            return {"state": "GRID"}

    res = simulate(hand_cfg(forecast={"horizon_h": 2, "grid": "perfect"}), HAND, Pre())
    df = res.timeseries
    assert list(df.state) == ["PRECHARGE", "PRECHARGE", "ISLAND", "GRID"]
    assert df.bess_charge_kw[0] == A(400 / 9) and df.curtail_kw[0] == A(50 - 400 / 9)
    assert df.grid_import_kw[1] == A(60) and df.soc[1] == A(0.9)
    assert df.bess_discharge_kw[2] == A(50) and df.unserved_kw[2] == A(30)  # 无预测时为 58
    assert df.soc[2] == A((90 - 50 / 0.9) / 100)
    s = summarize(res)
    assert s["energy_kwh"]["unserved"] == A(30) and s["indicators"]["lpsp"] == A(30 / 360)


# ---------------------------------------------------------------- 步内分段

S_BASE = {"name": "s1", "time": {"dt_h": 0.25}, "bess": dict(BESS),
          "grid": {"import_limit_kw": 100}, "genset": {"p_max_kw": 200, "p_min_kw": 0}}
S_DATA = pd.DataFrame({"pv_kw": [0.0, 30.0], "load_kw": [100.0, 100.0], "grid_available": [1, 0]})
VIA = [{"state": "TRANSFER", "duration_s": 12, "grid_connected": False, "bess_mode": "idle", "re_enabled": False},
       {"state": "GENSET_START", "duration_s": 48, "grid_connected": False}]
ISLAND_GENSET = {"state": "ISLAND_GENSET", "grid_connected": False, "genset_enabled": True}


class Seg:
    def step(self, obs):
        if obs.step == 0:
            return {"state": "GRID", "bess_mode": "idle"}
        return VIA + [ISLAND_GENSET]


def test_S1_grid_loss_transfer_genset_start():
    res = simulate(config_from_dict(S_BASE), S_DATA, Seg())
    r = res.timeseries.iloc[1]
    assert r.pv_kw == A(29.6) and r.curtail_kw == A(0.4)  # 12 s 母线失压，光伏脱网
    assert r.bess_discharge_kw == A(50 * 888 / 900) and r.genset_kw == A(20 * 840 / 900)
    assert r.unserved_kw == A((100 * 12 + 20 * 48) / 900) and r.load_served_kw == A(97.6)
    assert r.soc == A((50 - 50 / 0.9 * 888 / 3600) / 100) and r.bess_loss_kwh == A(50 * (1 / 0.9 - 1) * 888 / 3600)
    assert (r.state, r.n_segments, r.transitions) == ("ISLAND_GENSET", 3, 3)
    assert (r.island_s, r.unserved_s, r.unserved_max_kw, r.reserve_kw) == (900, 60, 100, 0)
    assert abs(r.balance_residual_kw) < 1e-9
    seg = res.segments
    assert list(seg.state) == ["TRANSFER", "GENSET_START", "ISLAND_GENSET"] and list(seg.duration_s) == [12, 48, 840]
    assert list(seg.unserved_kw) == A([100, 20, 0]) and list(seg.genset_kw) == A([0, 0, 20])
    assert res.extras["state_seconds"] == {"GRID": 900, "TRANSFER": 12, "GENSET_START": 48, "ISLAND_GENSET": 840}
    assert res.extras["transition_counts"] == {
        "GRID->TRANSFER": 1, "TRANSFER->GENSET_START": 1, "GENSET_START->ISLAND_GENSET": 1}
    s = summarize(res)
    assert s["energy_kwh"]["unserved"] == A(0.6)
    assert s["indicators"]["hours_unserved"] == A(60 / 3600) and s["indicators"]["hours_islanded"] == A(0.25)
    assert s["power_kw"]["unserved_peak"] == A(100)
    assert s["states"]["hours"]["TRANSFER"] == A(12 / 3600) and s["states"]["transitions"] == 3
    assert s["substep"] == {"steps_with_segments": 1, "unserved_events": 1, "unserved_event_max_s": 60}


def test_S1b_yaml_transition_table_equals_segment_list():
    ref = simulate(config_from_dict(S_BASE), S_DATA, Seg())
    sm = {"type": "schedule",
          "params": {"default": {"state": "GRID", "bess_mode": "idle"},
                     "events": [{"start": 1, "end": 2, **ISLAND_GENSET}]},
          "transitions": [{"from": "GRID*", "to": "ISLAND*", "via": VIA}]}
    res = simulate(config_from_dict({**S_BASE, "state_machine": sm}), S_DATA)
    pd.testing.assert_frame_equal(res.timeseries, ref.timeseries)
    pd.testing.assert_frame_equal(res.segments, ref.segments)
    # 不匹配的规则不触发；via 不短于一步时报错
    sm2 = {**sm, "transitions": [{"from": "ISLAND*", "to": "GRID*", "via": VIA}]}
    assert simulate(config_from_dict({**S_BASE, "state_machine": sm2}), S_DATA).segments is None
    sm3 = {**sm, "transitions": [{"via": [{"state": "T", "duration_s": 900, "grid_connected": False}]}]}
    with pytest.raises(ValueError):
        simulate(config_from_dict({**S_BASE, "state_machine": sm3}), S_DATA)
    with pytest.raises(ValueError):  # via 段必须带时长
        simulate(config_from_dict({**S_BASE, "state_machine": {**sm, "transitions": [{"via": [{"state": "T"}]}]}}),
                 S_DATA)


def test_S2_undersized_ups_bridges_part_of_the_gap():
    cfg = config_from_dict({**S_BASE, "load": {"ups": {"tiers": ["all"], "e_kwh": 0.5, "recharge_kw": 10}}})
    res = simulate(cfg, S_DATA, Seg())
    seg = res.segments
    assert list(seg.ups_discharge_kw) == A([100, 12.5, 0])  # 12 s 全桥接；48 s 内电量耗尽
    assert list(seg.unserved_kw) == A([0, 7.5, 0]) and list(seg.ups_soc) == A([1 / 3, 0, 1], abs=1e-12)
    assert seg.ups_charge_kw[2] == A(0.5 / (840 / 3600)) and seg.genset_kw[2] == A(20 + 0.5 / (840 / 3600))
    r = res.timeseries.iloc[1]
    assert r.ups_discharge_kw == A(2.0) and r.ups_charge_kw == A(2.0)
    assert r.unserved_kw == A(0.4) and r.load_served_kw == A(99.6) and r.genset_kw == A(20 + 2 / 3)
    assert (r.unserved_s, r.unserved_max_kw) == (48, A(7.5)) and abs(r.balance_residual_kw) < 1e-9
    u = summarize(res)["ups"]
    assert (u["events"], u["event_max_s"]) == (1, 60) and u["event_max_kwh"] == A(0.5) and u["soc_min"] == A(0, abs=1e-12)


class Forms(Seg):  # Directive / dict / 末项字符串 混用，零时长段只计转移
    def step(self, obs):
        if obs.step == 0:
            return Directive(state="GRID", bess_mode="idle")
        return (Directive.from_mapping(VIA[0]), VIA[1], {"state": "BLIP", "duration_s": 0}, "ISLAND_GENSET")


def test_segment_forms_and_validation():
    cfg = config_from_dict(S_BASE)
    ref = simulate(cfg, S_DATA, Seg()).timeseries
    ext = {"type": "external", "entry_point": f"{__name__}:Forms",
           "state_map": {"ISLAND_GENSET": {"grid_connected": False, "genset_enabled": True}}}
    res = simulate(cfg, S_DATA, ext)
    assert res.timeseries.transitions[1] == 4 and res.timeseries.n_segments[1] == 3
    pd.testing.assert_frame_equal(res.timeseries.drop(columns="transitions"), ref.drop(columns="transitions"))
    assert res.extras["state_seconds"]["BLIP"] == 0

    def run(ret):
        class F:
            def step(self, obs):
                return ret
        return simulate(cfg, S_DATA, F())

    for bad in ([], [{"state": "A"}, {"state": "B"}],                      # 空；非末段缺时长
                [{"state": "A", "duration_s": 901}, {"state": "B"}],        # 超过步长
                [{"state": "A", "duration_s": 10}, {"state": "B", "duration_s": 10}],  # 末段时长与剩余不符
                {"state": "A", "duration_s": 10},                           # 单一指令时长不等于步长
                [{"state": "A", "duration_s": float("nan")}, {"state": "B"}],
                [{"state": "A", "duration_s": -1}, {"state": "B"}],
                [{"state": "A", "duration_s": 1, "shed_tiers": ["nope"]}, {"state": "B"}]):
        with pytest.raises(ValueError):
            run(bad)
    with pytest.raises(TypeError):  # 字符串只能出现在末项
        simulate(cfg, S_DATA, {**ext, "entry_point": f"{__name__}:StrFirst"})
    with pytest.raises(ValueError):
        simulate(cfg, S_DATA, {**ext, "max_segments": 2})
    assert run({"state": "A", "duration_s": 900}).segments is None  # 等于步长的单一指令合法


class StrFirst:
    def step(self, obs):
        return ["ISLAND_GENSET", {"state": "B"}]


def test_unserved_event_spans_step_boundary():
    class Gap:  # 第 0 步最后 30 s 与第 1 步最初 20 s 失压：应记为一次 50 s 的事件
        def step(self, obs):
            dead = {"state": "DEAD", "grid_connected": False, "bess_mode": "idle"}
            if obs.step == 0:
                return [{"state": "GRID", "duration_s": 870, "bess_mode": "idle"}, dead]
            return [{**dead, "duration_s": 20}, {"state": "GRID", "bess_mode": "idle"}]

    res = simulate(config_from_dict(S_BASE), pd.DataFrame({"load_kw": [100.0, 100.0]}), Gap())
    assert res.extras["unserved_events"] == 1 and res.extras["unserved_event_max_s"] == 50
    assert res.extras["transition_counts"] == {"GRID->DEAD": 1, "DEAD->GRID": 1}
    assert list(res.timeseries.unserved_kw) == A([100 * 30 / 900, 100 * 20 / 900])


# ---------------------------------------------------------------- IT / 制冷

L_RAW = {"name": "L", "time": {"dt_h": 1.0}, "grid": {"import_limit_kw": 1200},
         "load": {"model": "it_cooling", "it": {"peak_kw": 1000},
                  "cooling": {"kwe_per_kwth": [[10, 0.10], [30, 0.30]], "aux_kwe_per_kwth": 0.05,
                              "tes": {"e_rated_kwhth": 1000, "q_charge_max_kwth": 500,
                                      "q_discharge_max_kwth": 500, "soc_init": 0.5}}}}
L_DATA = pd.DataFrame({"it_kw": [1000.0] * 4, "ambient_c": [10, 20, 30, 20]})


def test_L1_ambient_dependence_emergency_discharge_and_recharge():
    res = simulate(config_from_dict(L_RAW), L_DATA)
    df = res.timeseries
    assert list(df.cooling_nominal_kw) == A([100, 200, 300, 200])
    assert list(df.cooling_demand_kw) == A([125, 200, 200, 200])  # 步1 余量回充 +25；步3 放冷 -100
    assert list(df.grid_import_kw) == A([1125, 1200, 1200, 1200])
    assert list(df.plant_kwth) == A([1500, 1000, 600, 1000])
    assert list(df.tes_charge_kwth) == A([500, 0, 0, 0]) and list(df.tes_discharge_kwth) == A([0, 0, 400, 0])
    assert list(df.tes_soc) == A([1.0, 1.0, 0.6, 0.6]) and df.unserved_kw.sum() == 0
    assert df.thermal_residual_kwth.abs().max() < 1e-9 and df.balance_residual_kw.abs().max() < 1e-9
    s = summarize(res)
    assert s["energy_kwh"]["cooling_served"] == A(725) and s["energy_kwh"]["grid_import"] == A(4725)
    assert s["indicators"]["pue_proxy"] == A(4725 / 4000) and s["indicators"]["it_cooled_ratio"] == A(1.0)
    assert s["indicators"]["tes_equivalent_full_cycles"] == A(0.4)


def test_L1c_without_buffer_cooling_is_shed_and_heat_is_flagged():
    raw = copy.deepcopy(L_RAW)
    raw["load"]["cooling"]["tes"] = {}
    res = simulate(config_from_dict(raw), L_DATA)
    r = res.timeseries.iloc[2]
    assert r.unserved_kw == A(100) and r.shed_cooling_kw == A(100) and r.shed_it_kw == 0
    assert r.plant_kwth == A(2000 / 3) and r.cooling_short_kwth == A(1000 / 3)
    ind = summarize(res)["indicators"]
    assert ind["lpsp"] == A(100 / 4800) and ind["it_served_ratio"] == A(1.0)
    assert ind["it_cooled_ratio"] == A((4000 - 1000 / 3) / 4000) and ind["hours_cooling_short"] == 1


def test_L2_tes_setpoint_composes_with_import_limit():
    class Sp:
        def step(self, obs):
            return {"state": "X", "bess_mode": "idle", "tes_mode": "setpoint",
                    "tes_setpoint_kwth": 300 if obs.step == 0 else -200}

    raw = copy.deepcopy(L_RAW)
    raw["bess"] = dict(BESS)
    df = simulate(config_from_dict(raw), pd.DataFrame({"it_kw": [1000.0] * 2, "ambient_c": [30, 10]}), Sp()).timeseries
    # 步A：计划放冷 300 → 制冷 225，总 1225 > 1200，缺 25 → 再放 100 kWth
    assert df.tes_discharge_kwth[0] == A(400) and df.cooling_demand_kw[0] == A(200) and df.grid_import_kw[0] == A(1200)
    assert df.tes_soc[0] == A(0.1) and df.unserved_kw[0] == 0
    # 步B：充冷 200 → 制冷 0.05*1000 + 0.05*1200 = 110
    assert df.tes_charge_kwth[1] == A(200) and df.cooling_demand_kw[1] == A(110) and df.grid_import_kw[1] == A(1110)
    assert df.tes_soc[1] == A(0.3) and (df.bess_charge_kw + df.bess_discharge_kw).sum() == 0


def test_it_cooling_flat_curve_equals_aggregate_tiers():
    data = synthetic_profiles(days=20, dt_h=1.0, seed=5, outages=[(100, 30)])
    common = {"pv": {"capacity_kw": 150}, "wind": {"capacity_kw": 100}, "bess": dict(BESS),
              "grid": {"import_limit_kw": 80, "export_limit_kw": 20}, "genset": {"p_max_kw": 40, "p_min_kw": 10}}
    agg = simulate(config_from_dict({**common, "load": {"peak_kw": 100, "tiers": [
        {"name": "cooling", "priority": 1, "share": 0.2}, {"name": "it", "priority": 0, "share": 0.8}]}}), data)
    split = simulate(config_from_dict({**common, "load": {"model": "it_cooling", "it": {"peak_kw": 80},
                                                          "cooling": {"kwe_per_kwth": [[0, 0.25]]}}}),
                     data.rename(columns={"load_pu": "it_pu"}))
    assert agg.timeseries.unserved_kw.sum() > 0 and agg.timeseries.shed_it_kw.sum() > 0
    cols = [c for c in agg.timeseries.columns if c not in ("timestamp", "state", "grid_connected")]
    np.testing.assert_allclose(split.timeseries[cols].to_numpy(float), agg.timeseries[cols].to_numpy(float), atol=1e-9)


# ---------------------------------------------------------------- 组合

C_RAW = {"name": "C1", "time": {"dt_h": 0.25},
         "bess": {**BESS, "e_rated_kwh": 2000, "p_charge_max_kw": 600, "p_discharge_max_kw": 600,
                  "eta_charge": 1.0, "eta_discharge": 1.0},
         "genset": {"p_max_kw": 1500, "p_min_kw": 0},
         "load": {"model": "it_cooling", "it": {"peak_kw": 1000},
                  "cooling": {"kwe_per_kwth": [[20, 0.25]], "aux_kwe_per_kwth": 0.05, "tes": {"e_rated_kwhth": 100}},
                  "ups": {"e_kwh": 20, "recharge_kw": 100}}}


class Comp:
    def step(self, obs):
        if obs.step != 1:
            return {"state": "GRID", "bess_mode": "idle"}
        return [{"state": "TRANSFER", "duration_s": 3, "grid_connected": False, "bess_mode": "idle", "re_enabled": False},
                {"state": "GENSET_START", "duration_s": 27, "grid_connected": False},
                {"state": "CHILLER_RESTART", "duration_s": 300, "grid_connected": False, "genset_enabled": True,
                 "shed_tiers": ["cooling"]},
                {"state": "ISLAND", "grid_connected": False, "genset_enabled": True}]


def test_C1_all_features_transfer_genset_start_chiller_restart():
    res = simulate(config_from_dict(C_RAW), pd.DataFrame({"it_kw": [1000.0] * 3, "grid_available": [1, 0, 1]}), Comp())
    seg = res.segments
    # 逐段：UPS 桥接 IT；蓄冷承担全部排热直到冷机恢复
    assert list(seg.ups_discharge_kw) == A([1000, 400, 0, 0]) and list(seg.shed_it_kw) == A([0, 0, 0, 0], abs=1e-9)
    assert list(seg.unserved_kw) == A([50, 50, 0, 0])  # 仅制冷辅机（aux）失电
    assert list(seg.tes_discharge_kwth) == A([1000, 1000, 1000, 0]) and list(seg.plant_kwth) == A([0, 0, 0, 1000])
    assert list(seg.bess_discharge_kw) == A([0, 600, 600, 600]) and list(seg.genset_kw) == A([0, 0, 446, 650])
    assert list(seg.ups_charge_kw) == A([0, 0, 46, 0]) and seg.cooling_short_kwth.sum() == 0
    r = res.timeseries.iloc[1]
    assert r.bess_discharge_kw == A(598) and r.genset_kw == A((446 * 300 + 650 * 570) / 900)
    assert r.ups_discharge_kw == A(46 / 3) and r.ups_charge_kw == A(46 / 3) and r.ups_soc == A(1.0)
    assert r.unserved_kw == A(5 / 3) and r.shed_forced_kw == A(250 / 3) and r.shed_cooling_kw == A(85)
    assert r.load_demand_kw == A(1243 + 1 / 3) and r.load_served_kw == A(1158 + 1 / 3)
    assert r.tes_discharge_kwth == A(1100 / 3) and r.plant_kwth == A(1900 / 3) and r.tes_soc == A(1 / 12)
    assert r.soc == A(0.42525) and r.transitions == 4 and r.unserved_s == 30 and r.unserved_max_kw == A(50)
    assert abs(r.balance_residual_kw) < 1e-9 and abs(r.thermal_residual_kwth) < 1e-9
    # 复电后用下网裕度回充蓄冷：366.67 kWth × 0.20 = 73.33 kW
    r2 = res.timeseries.iloc[2]
    assert r2.cooling_demand_kw == A(250 + 220 / 3) and r2.grid_import_kw == A(1250 + 220 / 3) and r2.tes_soc == A(1.0)
    u = summarize(res)["ups"]
    assert u["events"] == 1 and u["event_max_s"] == 30 and u["event_max_kwh"] == A(23 / 6)


@pytest.mark.parametrize("dt_h", [1.0, 0.25])
def test_closure_with_all_features(dt_h):
    per_day = int(24 / dt_h)
    data = synthetic_profiles(days=40, dt_h=dt_h, seed=2, aidc=True,
                              outages=[(5 * per_day, per_day // 2), (20 * per_day + 3, 2 * per_day)])
    cfg = config_from_dict({
        "pv": {"capacity_kw": 5000}, "wind": {"capacity_kw": 3000},
        "load": {"model": "it_cooling", "peak_kw": 200, "tiers": [{"name": "office", "priority": 3, "share": 1.0}],
                 "it": {"peak_kw": 2400},
                 "cooling": {"kwe_per_kwth": [[5, 0.06], [15, 0.10], [25, 0.20], [35, 0.30]], "aux_kwe_per_kwth": 0.04,
                             "tes": {"e_rated_kwhth": 800, "q_charge_max_kwth": 400, "loss_per_h": 0.001}},
                 "ups": {"e_kwh": 300, "recharge_kw": 200}},
        "bess": {"e_rated_kwh": 6000, "p_charge_max_kw": 2000, "p_discharge_max_kw": 2000},
        "grid": {"import_limit_kw": 2600, "export_limit_kw": 300},
        "genset": {"p_max_kw": 1500, "p_min_kw": 400},
        "forecast": {"horizon_h": 4, "source": "persistence", "persistence_lag_h": 24},
        "state_machine": {"type": "rule_based", "params": {"reserve_soc": 0.3}, "transitions": [
            {"from": "GRID*", "to": "ISLAND*", "via": [
                {"state": "TRANSFER", "duration_s": 10, "grid_connected": False, "bess_mode": "idle",
                 "re_enabled": False},
                {"state": "CHILLER_RESTART", "duration_s": 300, "grid_connected": False, "genset_enabled": True,
                 "shed_tiers": ["cooling"]}]}]},
    })
    res = simulate(cfg, data.assign(other_pu=0.5))
    df, dt, b, tes = res.timeseries, res.dt_h, cfg.bess, cfg.cooling.tes
    assert df.balance_residual_kw.abs().max() < 1e-6 and df.thermal_residual_kwth.abs().max() < 1e-6
    stored = (df.bess_charge_kw.sum() * b.eta_charge - df.bess_discharge_kw.sum() / b.eta_discharge) * dt
    assert stored == A((df.soc.iloc[-1] - b.soc_init) * b.e_rated_kwh, abs=1e-6)
    assert (df.ups_charge_kw.sum() - df.ups_discharge_kw.sum()) * dt == A((df.ups_soc.iloc[-1] - 1) * 300, abs=1e-6)
    assert df.soc.between(b.soc_min - 1e-9, b.soc_max + 1e-9).all()
    assert df.tes_soc.between(-1e-9, 1 + 1e-9).all() and df.ups_soc.between(-1e-9, 1 + 1e-9).all()
    # 热缓冲台账（含静态损失）：逐步复算
    e = tes.soc_init * tes.e_rated_kwhth
    for ch, dis, soc in zip(df.tes_charge_kwth, df.tes_discharge_kwth, df.tes_soc):
        e = e * (1 - tes.loss_per_h * dt) + (ch - dis) * dt
        assert soc * tes.e_rated_kwhth == A(e, abs=1e-6)
    num = df.drop(columns=["timestamp", "state", "grid_connected", "balance_residual_kw", "thermal_residual_kwth"])
    assert (num >= -1e-9).all().all()
    assert df.grid_import_kw.max() <= 2600 + 1e-9 and df.grid_export_kw.max() <= 300 + 1e-9
    assert not ((df.grid_import_kw > 1e-6) & (df.grid_export_kw > 1e-6)).any()
    crit = df.shed_it_kw > 1e-6  # IT 被切时制冷必已全切
    assert (df.loc[crit, "shed_cooling_kw"] >= df.loc[crit, "cooling_demand_kw"] - 1e-6).all()
    s = summarize(res)
    assert s["substep"]["steps_with_segments"] == 2 and s["states"]["transition_counts"]["GRID_NORMAL->TRANSFER"] == 2
    assert sum(s["states"]["hours"].values()) == A(s["duration_h"])


def test_v02_config_validation():
    def bad(mutate):
        raw = copy.deepcopy(C_RAW)
        mutate(raw)
        with pytest.raises(ValueError):
            config_from_dict(raw)

    bad(lambda r: r["load"].update(model="bogus"))
    bad(lambda r: r["load"]["cooling"].pop("kwe_per_kwth"))
    bad(lambda r: r["load"]["cooling"].update(kwe_per_kwth=[[20, 0.2], [10, 0.3]]))
    bad(lambda r: r["load"]["cooling"].update(aux_kwe_per_kwth=0.3))
    bad(lambda r: r["load"]["cooling"].update(priority=0))
    bad(lambda r: r["load"].update(tiers=[{"name": "it", "priority": 1, "share": 1.0}]))
    bad(lambda r: r["load"]["ups"].pop("recharge_kw"))
    bad(lambda r: r["load"]["ups"].update(tiers=["nope"]))
    bad(lambda r: r["load"].update(typo=1))
    bad(lambda r: r.update(forecast={"source": "magic"}))
    with pytest.raises(ValueError):  # aggregate 模式下 UPS 必须指明所带分级
        config_from_dict({"load": {"ups": {"e_kwh": 1, "recharge_kw": 1}}})
    cfg = config_from_dict(C_RAW)
    with pytest.raises(ValueError):  # it_cooling 下出现 load_kw 会重复计入
        simulate(cfg, pd.DataFrame({"it_kw": [1.0], "load_kw": [1.0]}))
    raw = copy.deepcopy(L_RAW)
    with pytest.raises(ValueError):  # 多点曲线必须有环境温度
        simulate(config_from_dict(raw), pd.DataFrame({"it_kw": [1.0]}))
    with pytest.raises(ValueError):
        Directive(state="x", tes_mode="bogus")


def test_one_year_15min_runs_fast_enough():
    import time
    data = synthetic_profiles(days=365, dt_h=0.25, seed=0, aidc=True, outages=[(1000, 8)])
    raw = copy.deepcopy(C_RAW)
    raw["forecast"] = {"horizon_h": 24}
    raw["pv"], raw["wind"] = {"capacity_kw": 2000}, {"capacity_kw": 1000}
    t0 = time.perf_counter()
    res = simulate(config_from_dict(raw), data, {"type": "rule_based"})
    assert len(res.timeseries) == 35040 and time.perf_counter() - t0 < 30  # 宽松上限，实测约 2 s


# ---------------------------------------------------------------- 评审后补充的回归测试

def test_review_thermal_balance_closes_under_odd_shed_combinations():
    base = {"time": {"dt_h": 0.25}, "grid": {"import_limit_kw": 50},
            "load": {"model": "it_cooling", "it": {"peak_kw": 100}, "cooling": {"kwe_per_kwth": [[20, 0.0]]}}}
    sm = lambda **d: {"type": "schedule", "params": {"events": [], "default": d}}  # noqa: E731
    # e(T) = 0 且 IT 被部分切除：机组只排实际发热
    r = simulate(config_from_dict(base), pd.DataFrame({"it_kw": [100.0]}), sm()).timeseries.iloc[0]
    assert (r.it_served_kw, r.plant_kwth, r.thermal_residual_kwth) == (A(50), A(50), A(0, abs=1e-9))
    # e(T) = 0 时主动切除制冷仍然生效
    r = simulate(config_from_dict(base), pd.DataFrame({"it_kw": [40.0]}), sm(shed_tiers=["cooling"])).timeseries.iloc[0]
    assert (r.plant_kwth, r.cooling_short_kwth) == (0, A(40))
    with pytest.raises(ValueError):  # UPS 带制冷而不带 IT
        config_from_dict({"load": {"model": "it_cooling", "cooling": {"kwe_per_kwth": [[20, 0.3]]},
                                   "ups": {"tiers": ["cooling"], "e_kwh": 1, "recharge_kw": 1}}})


def test_review_idle_bess_does_not_absorb_genset_excess():
    cfg = hand_cfg(grid={"connected": False}, genset={"p_max_kw": 100, "p_min_kw": 40})
    sm = {"type": "schedule", "params": {"events": [], "default": {
        "state": "X", "grid_connected": False, "genset_enabled": True, "bess_mode": "idle"}}}
    r = simulate(cfg, pd.DataFrame({"load_kw": [10.0]}), sm).timeseries.iloc[0]
    assert (r.bess_charge_kw, r.dump_kw, r.genset_kw) == (0, A(30), A(40)) and abs(r.balance_residual_kw) < 1e-9


def test_review_interface_hardening():
    cfg = config_from_dict(S_BASE)
    tr = [{"from": "GRID*", "to": "ISLAND*", "via": VIA}]

    class FullStep:  # 单一指令带 duration_s = 步长，遇到转移表时不应报错
        def step(self, obs):
            return {"state": "GRID", "bess_mode": "idle", "duration_s": 900} if obs.step == 0 else \
                {**ISLAND_GENSET, "duration_s": 900}

    from elbalance.fsm import _Adapter
    ref = simulate(cfg, S_DATA, Seg()).timeseries
    pd.testing.assert_frame_equal(simulate(cfg, S_DATA, _Adapter(FullStep(), None, tr)).timeseries, ref)
    with pytest.raises(ValueError):
        _Adapter(FullStep(), None, tr, max_segments=2)
    with pytest.raises(ValueError):
        _Adapter(FullStep(), None, None, max_segments=0)

    class Reuse:  # 复用并改写 Directive，绕过构造时的校验
        d = Directive(state="A", duration_s=1)

        def step(self, obs):
            self.d.duration_s = float("nan")
            return [self.d, {"state": "B"}]

    with pytest.raises(ValueError):
        simulate(cfg, S_DATA, Reuse())

    class OneItemList:
        def step(self, obs):
            obs.prev["soc"] = -1      # 写 obs.prev / obs.signals 不得污染结果
            obs.signals["x"] = 1
            assert "x" not in obs.signals or obs.signals == {"x": 1}
            return [{"state": "GRID", "grid_connected": 1}]

    res = simulate(cfg, S_DATA, OneItemList())
    assert "n_segments" in res.timeseries and "substep" in summarize(res)  # 用过列表即输出分段统计
    assert (res.timeseries.soc >= 0).all() and res.timeseries.grid_connected.dtype == bool
    assert summarize(res)["indicators"]["hours_islanded"] == A(0.25)


def test_review_config_and_input_strictness():
    for raw in ({"state_machine": {"type": "rule_based", "transition": []}}, {"pv": {"capacity": 1}},
                {"time": {"dt": 1}}, {"timeseries": {"file": "x"}}, {"reserve": {"pu": 1}},
                {"bess": {"e_rated_kwh": float("nan")}}, {"forecast": {"horizon_h": "abc"}},
                {"load": {"model": "it_cooling", "cooling": {"kwe_per_kwth": [[20, float("nan")]]}}},
                {"load": {"model": "it_cooling", "cooling": {"kwe_per_kwth": [20, 0.3]}}},
                {"load": {"model": "it_cooling", "it": {"heat_pu": 0}, "cooling": {"kwe_per_kwth": [[20, 0.3]]}}}):
        with pytest.raises(ValueError):
            config_from_dict(raw)
    with pytest.raises(ValueError):
        simulate(hand_cfg(), HAND, {"type": "rule_based", "max_segment": 3})
    assert config_from_dict({"forecast": {"horizon_h": "4e0"}, "bess": {"e_rated_kwh": "1e2"}}).bess.e_rated_kwh == 100.0
    with pytest.raises(ValueError):  # 电网预测列含缺失值
        simulate(hand_cfg(forecast={"horizon_h": 1, "grid": "columns"}),
                 HAND.assign(fc_grid_available=[1, None, 1, 1]), Recorder())
    # 单点曲线 + ambient_c 列：columns 来源同样要求并给出 fc_ambient_c
    raw = {"time": {"dt_h": 1.0}, "forecast": {"horizon_h": 1, "source": "columns"},
           "load": {"model": "it_cooling", "it": {"peak_kw": 1}, "cooling": {"kwe_per_kwth": [[20, 0.2]]}}}
    data = pd.DataFrame({"it_kw": [1.0, 1.0], "ambient_c": [5.0, 6.0], "fc_it_kw": [1.0, 1.0]})
    with pytest.raises(ValueError):
        simulate(config_from_dict(raw), data, Recorder())
    rec = Recorder()
    simulate(config_from_dict(raw), data.assign(fc_ambient_c=[5.5, 6.5]), rec)
    assert rec.seen[0]["ambient_c"] == [6.5]
