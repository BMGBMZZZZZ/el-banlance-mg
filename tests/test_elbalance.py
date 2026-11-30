import math

import pandas as pd
import pytest

from elbalance import Directive, simulate, summarize
from elbalance.config import config_from_dict
from elbalance.profiles import synthetic_profiles


def hand_cfg(**over):
    raw = {
        "name": "hand", "time": {"dt_h": 1.0},
        "bess": {"e_rated_kwh": 100, "p_charge_max_kw": 50, "p_discharge_max_kw": 50,
                 "eta_charge": 0.9, "eta_discharge": 0.9, "soc_min": 0.1, "soc_max": 0.9, "soc_init": 0.5},
        "grid": {"import_limit_kw": 100, "export_limit_kw": 0},
    }
    raw.update(over)
    return config_from_dict(raw)


HAND = pd.DataFrame({
    "pv_kw": [150, 0, 20, 100], "load_kw": [100, 60, 100, 100], "grid_available": [1, 1, 0, 1],
})


def test_hand_calculation():
    """README 验算案例：4 步手算。"""
    res = simulate(hand_cfg(), HAND)
    df = res.timeseries
    # 步1 余电 50：充电受能量限制 (90-50)/0.9 = 44.444，其余 5.556 弃电（不上网）
    assert df.bess_charge_kw[0] == pytest.approx(400 / 9)
    assert df.curtail_kw[0] == pytest.approx(50 - 400 / 9)
    assert df.soc[0] == pytest.approx(0.9)
    # 步2 缺额 60：放电 50（功率限制），下网 10；电芯侧 -55.556 kWh
    assert df.bess_discharge_kw[1] == pytest.approx(50)
    assert df.grid_import_kw[1] == pytest.approx(10)
    assert df.soc[1] == pytest.approx((90 - 50 / 0.9) / 100)
    # 步3 停电，缺额 80：放电受能量限制 (34.444-10)*0.9 = 22，失负荷 58
    assert df.state[2] == "ISLAND_NORMAL" and not df.grid_connected[2]
    assert df.bess_discharge_kw[2] == pytest.approx(22)
    assert df.unserved_kw[2] == pytest.approx(58)
    assert df.soc[2] == pytest.approx(0.1)
    # 步4 复电，源荷恰好平衡
    assert df.state[3] == "GRID_NORMAL"
    assert df[["grid_import_kw", "bess_charge_kw", "bess_discharge_kw", "curtail_kw"]].iloc[3].abs().sum() == pytest.approx(0)

    s = summarize(res)
    assert s["energy_kwh"]["unserved"] == pytest.approx(58)
    assert s["indicators"]["lpsp"] == pytest.approx(58 / 360)
    assert s["indicators"]["curtailment_rate"] == pytest.approx((50 - 400 / 9) / 270)
    assert s["indicators"]["green_share"] == pytest.approx(1 - 10 / 302)
    assert s["check"]["max_abs_balance_residual_kw"] < 1e-9


def _energy_closure(res):
    df, dt, b = res.timeseries, res.dt_h, res.config.bess
    stored = (df.bess_charge_kw.sum() * b.eta_charge - df.bess_discharge_kw.sum() / b.eta_discharge) * dt
    assert stored == pytest.approx((df.soc.iloc[-1] - b.soc_init) * b.e_rated_kwh, abs=1e-6)
    assert df.balance_residual_kw.abs().max() < 1e-6
    assert df.soc.between(b.soc_min - 1e-9, b.soc_max + 1e-9).all()
    assert (df.drop(columns=["state", "grid_connected", "balance_residual_kw", "timestamp"],
                    errors="ignore") >= -1e-9).all().all()


@pytest.mark.parametrize("dt_h", [1.0, 0.25])
def test_annual_closure_and_constraints(dt_h):
    per_day = int(24 / dt_h)
    data = synthetic_profiles(days=60, dt_h=dt_h, seed=1, outages=[(10 * per_day, 2 * per_day)])
    cfg = config_from_dict({
        "pv": {"capacity_kw": 6000}, "wind": {"capacity_kw": 4000},
        "load": {"peak_kw": 3000, "tiers": [
            {"name": "critical", "priority": 1, "share": 0.7},
            {"name": "sheddable", "priority": 3, "share": 0.3}]},
        "bess": {"e_rated_kwh": 8000, "p_charge_max_kw": 2000, "p_discharge_max_kw": 2000},
        "grid": {"import_limit_kw": 2500, "export_limit_kw": 500},
        "genset": {"p_max_kw": 1200, "p_min_kw": 400},
        "state_machine": {"type": "rule_based", "params": {"reserve_soc": 0.3}},
    })
    res = simulate(cfg, data)
    df = res.timeseries
    assert res.dt_h == dt_h
    _energy_closure(res)
    assert df.grid_import_kw.max() <= 2500 + 1e-9 and df.grid_export_kw.max() <= 500 + 1e-9
    island = ~df.grid_connected
    assert island.sum() == 2 * per_day
    assert df.loc[island, ["grid_import_kw", "grid_export_kw"]].abs().sum().sum() == 0
    assert df.loc[~island, "genset_kw"].sum() == 0
    on = df.genset_kw > 0
    assert (df.loc[on, "genset_kw"] >= 400 - 1e-9).all()
    # 缺额先切 sheddable，切完才动 critical
    crit = df.shed_critical_kw > 1e-9
    assert (df.loc[crit, "shed_sheddable_kw"] >= 0.3 * df.loc[crit, "load_demand_kw"] - 1e-6).all()
    assert {"GRID_NORMAL", "ISLAND_NORMAL"} <= set(df.state)


def test_genset_min_load_excess_goes_to_bess_then_dump():
    data = pd.DataFrame({"load_kw": [10.0, 10.0]})
    # 有储能：最小出力 40 > 负荷 10，多余 30 充入储能
    cfg = hand_cfg(grid={"connected": False}, genset={"p_max_kw": 100, "p_min_kw": 40},
                   bess={"e_rated_kwh": 100, "p_charge_max_kw": 50, "p_discharge_max_kw": 0,
                         "soc_min": 0.1, "soc_max": 0.9, "soc_init": 0.5})
    df = simulate(cfg, data).timeseries
    assert df.genset_kw[0] == pytest.approx(40) and df.bess_charge_kw[0] == pytest.approx(30)
    # 无储能：多余功率只能进假负载
    cfg = hand_cfg(grid={"connected": False}, genset={"p_max_kw": 100, "p_min_kw": 40}, bess={})
    df = simulate(cfg, data).timeseries
    assert df.dump_kw[0] == pytest.approx(30) and abs(df.balance_residual_kw[0]) < 1e-9


class NameOnly:
    """外部状态机最小形态：只返回状态名。"""

    def step(self, obs):
        assert set(obs.as_dict()) >= {"step", "soc", "grid_available", "signals", "prev"}
        return "PEAK" if obs.signals["price"] > 1 else "VALLEY"


def test_external_state_names_with_state_map_and_signals():
    data = pd.DataFrame({"pv_kw": [0, 0, 0], "load_kw": [50, 50, 50], "price": [0.3, 1.5, 0.3]})
    sm = {"type": "external", "entry_point": f"{__name__}:NameOnly", "state_map": {
        "VALLEY": {"bess_mode": "setpoint", "bess_setpoint_kw": -30, "allow_grid_charge": True},
        "PEAK": {"bess_mode": "setpoint", "bess_setpoint_kw": 40},
    }}
    df = simulate(hand_cfg(), data, state_machine=sm).timeseries
    assert list(df.state) == ["VALLEY", "PEAK", "VALLEY"]
    assert df.bess_charge_kw[0] == pytest.approx(30) and df.grid_import_kw[0] == pytest.approx(80)
    assert df.bess_discharge_kw[1] == pytest.approx(40) and df.grid_import_kw[1] == pytest.approx(10)
    with pytest.raises(KeyError):
        simulate(hand_cfg(), data, state_machine={**sm, "state_map": {}})


def test_setpoint_respects_limits():
    class Fixed:
        def __init__(self, **kw):
            self.kw = kw

        def step(self, obs):
            return {"state": "X", "bess_mode": "setpoint", **self.kw}

    data = pd.DataFrame({"pv_kw": [0.0], "load_kw": [90.0]})
    # 从电网充电不得突破下网限值：100 - 90 = 10
    df = simulate(hand_cfg(), data, Fixed(bess_setpoint_kw=-50, allow_grid_charge=True)).timeseries
    assert df.bess_charge_kw[0] == pytest.approx(10) and df.grid_import_kw[0] == pytest.approx(100)
    # 不允许电网充电且无余电：不充
    df = simulate(hand_cfg(), data, Fixed(bess_setpoint_kw=-50)).timeseries
    assert df.bess_charge_kw[0] == 0
    # 不上网时强制放电不得超过负荷（不造成反送/弃电）
    data = pd.DataFrame({"pv_kw": [0.0], "load_kw": [20.0]})
    df = simulate(hand_cfg(), data, Fixed(bess_setpoint_kw=50)).timeseries
    assert df.bess_discharge_kw[0] == pytest.approx(20) and df.grid_export_kw[0] == 0
    # 状态机只能收紧、不能放宽硬限值
    df = simulate(hand_cfg(), data, Fixed(bess_setpoint_kw=50, export_limit_kw=1000, soc_min=0.0)).timeseries
    assert df.grid_export_kw[0] == 0


def test_schedule_fsm_forced_shed_and_island():
    data = pd.DataFrame({"pv_kw": [0.0] * 4, "load_kw": [100.0] * 4})
    cfg = hand_cfg(load={"tiers": [{"name": "a", "priority": 1, "share": 0.6},
                                   {"name": "b", "priority": 2, "share": 0.4}]},
                   state_machine={"type": "schedule", "params": {
                       "default": {"state": "NORMAL", "bess_mode": "idle"},
                       "events": [{"start": 1, "end": 3, "state": "OUTAGE", "grid_connected": False,
                                   "shed_tiers": ["b"]}]}})
    df = simulate(cfg, data).timeseries
    assert list(df.state) == ["NORMAL", "OUTAGE", "OUTAGE", "NORMAL"]
    assert df.shed_forced_kw[1] == pytest.approx(40)
    assert df.bess_discharge_kw[1] == pytest.approx(36)  # (50-10)*0.9，能量限制
    assert df.unserved_kw[1] == pytest.approx(24) and df.shed_a_kw[1] == pytest.approx(24)
    assert df.grid_import_kw[3] == pytest.approx(100)


def test_input_validation():
    with pytest.raises(ValueError):
        config_from_dict({"bess": {"soc_min": 0.6, "soc_init": 0.5}})
    with pytest.raises(ValueError):
        config_from_dict({"bes": {}})
    with pytest.raises(ValueError):
        Directive(state="x", bess_mode="bogus")
    with pytest.raises(ValueError):
        simulate(hand_cfg(), pd.DataFrame({"load_kw": [1.0, math.nan]}))
    with pytest.raises(ValueError):  # 无时间戳又无 dt_h
        simulate(config_from_dict({}), pd.DataFrame({"load_kw": [1.0]}))
