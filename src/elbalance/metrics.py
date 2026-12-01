"""电力电量平衡指标汇总。指标口径见 README「指标定义」。"""
from __future__ import annotations

from typing import Any

import numpy as np

from .engine import SimulationResult


def _ratio(a: float, b: float) -> float | None:
    return a / b if b > 0 else None


def summarize(res: SimulationResult) -> dict[str, Any]:
    df, dt, cfg = res.timeseries, res.dt_h, res.config
    e = lambda col: float(df[col].sum() * dt)  # noqa: E731  kW 列 → kWh

    re_avail = e("pv_avail_kw") + e("wind_avail_kw")
    re_gen = e("pv_kw") + e("wind_kw")
    demand, served = e("load_demand_kw"), e("load_served_kw")
    imp, exp, gen = e("grid_import_kw"), e("grid_export_kw"), e("genset_kw")
    dis = e("bess_discharge_kw")
    state = df["state"]

    energy = {
        "load_demand": demand, "load_served": served,
        "shed_forced": e("shed_forced_kw"), "unserved": e("unserved_kw"),
        **{f"shed_{t.name}": e(f"shed_{t.name}_kw") for t in cfg.tiers},
        "pv_available": e("pv_avail_kw"), "wind_available": e("wind_avail_kw"),
        "pv_generated": e("pv_kw"), "wind_generated": e("wind_kw"),
        "curtailed": e("curtail_kw"),
        "grid_import": imp, "grid_export": exp, "genset": gen, "dump": e("dump_kw"),
        "bess_charge": e("bess_charge_kw"), "bess_discharge": dis,
        "bess_loss": float(df["bess_loss_kwh"].sum()),
    }
    power = {
        "load_peak": float(df["load_demand_kw"].max()),
        "grid_import_peak": float(df["grid_import_kw"].max()),
        "grid_export_peak": float(df["grid_export_kw"].max()),
        "unserved_peak": float(df["unserved_kw"].max()),
        "curtail_peak": float(df["curtail_kw"].max()),
        "genset_peak": float(df["genset_kw"].max()),
        # 下网不设限时备用为无穷大，记为 None
        "reserve_min": float(df["reserve_kw"].min()) if np.isfinite(df["reserve_kw"].min()) else None,
        "reserve_short_peak": float(df["reserve_short_kw"].max()),
    }
    b = cfg.bess
    indicators = {
        # 弃电率 = 弃电量 / 风光可发电量
        "curtailment_rate": _ratio(energy["curtailed"], re_avail),
        # 自发自用率 = (风光实发 - 上网) / 风光实发
        "self_consumption_rate": _ratio(re_gen - exp, re_gen),
        # 绿电占比（自给率口径）= 1 - (下网 + 备用电源) / 实供负荷
        "green_share": None if served <= 0 else max(0.0, 1 - (imp + gen) / served),
        # 缺电率 LPSP = (主动切除 + 缺额切除) / 负荷需求
        "lpsp": _ratio(demand - served, demand),
        "hours_unserved": float((df["unserved_kw"] > 1e-6).sum() * dt),
        "hours_curtailed": float((df["curtail_kw"] > 1e-6).sum() * dt),
        "hours_islanded": float((~df["grid_connected"].astype(bool)).sum() * dt),
        "hours_reserve_short": float((df["reserve_short_kw"] > 1e-6).sum() * dt),
        # 等效满充放次数 = 电芯侧放电量 / 额定能量
        "bess_equivalent_full_cycles": _ratio(dis / b.eta_discharge, b.e_rated_kwh),
        "soc_min": float(df["soc"].min()), "soc_max": float(df["soc"].max()),
        "soc_end": float(df["soc"].iloc[-1]),
    }
    out: dict[str, Any] = {
        "name": cfg.name,
        "steps": len(df), "dt_h": dt, "duration_h": len(df) * dt,
        "energy_kwh": energy,
        "power_kw": power,
        "indicators": indicators,
        "states": {
            "hours": {k: float(v * dt) for k, v in state.value_counts().items()},
            "transitions": int((state != state.shift()).sum() - 1),
        },
        "check": {"max_abs_balance_residual_kw": float(df["balance_residual_kw"].abs().max())},
    }
    ex = res.extras

    if "it_demand_kw" in df:  # IT / 制冷分开建模
        it_dem, it_srv = e("it_demand_kw"), e("it_served_kw")
        cool_srv = e("cooling_demand_kw") - e("shed_cooling_kw")
        short = e("cooling_short_kwth")
        tes = cfg.cooling.tes
        energy.update(it_demand=it_dem, it_served=it_srv, cooling_nominal=e("cooling_nominal_kw"),
                      cooling_demand=e("cooling_demand_kw"), cooling_served=cool_srv)
        out["thermal_kwhth"] = {
            "heat_load": e("heat_load_kwth"), "plant": e("plant_kwth"),
            "tes_charge": e("tes_charge_kwth"), "tes_discharge": e("tes_discharge_kwth"),
            "cooling_short": short,
        }
        power["plant_peak_kwth"] = float(df["plant_kwth"].max())
        indicators.update(
            # 模型母线电量比，不是认证口径的 PUE
            pue_proxy=_ratio(served, it_srv),
            cooling_load_factor=_ratio(cool_srv, it_srv),
            it_served_ratio=_ratio(it_srv, it_dem),
            # 既供上电又得到冷却的 IT 电量占比
            it_cooled_ratio=_ratio(it_srv - short / cfg.it.heat_pu, it_dem),
            hours_cooling_short=float((df["cooling_short_kwth"] > 1e-6).sum() * dt),
        )
        if tes.e_rated_kwhth > 0:
            indicators.update(
                tes_equivalent_full_cycles=e("tes_discharge_kwth") / tes.e_rated_kwhth,
                tes_soc_min=float(df["tes_soc"].min()), tes_soc_end=float(df["tes_soc"].iloc[-1]),
            )
        out["check"]["max_abs_thermal_residual_kwth"] = float(df["thermal_residual_kwth"].abs().max())

    if "ups_charge_kw" in df:
        energy.update(ups_charge=e("ups_charge_kw"), ups_discharge=e("ups_discharge_kw"))
        out["ups"] = {
            "discharge_kwh": e("ups_discharge_kw"), "charge_kwh": e("ups_charge_kw"),
            "events": int(ex["ups_events"]), "event_max_s": float(ex["ups_event_max_s"]),
            "event_max_kwh": float(ex["ups_event_max_kwh"]),
            "soc_min": float(ex["ups_soc_min"]),
        }

    if "n_segments" in df:  # 用到了步内分段：状态时长、离网与失负荷时长改按秒统计
        out["states"] = {
            "hours": {k: v / 3600.0 for k, v in ex["state_seconds"].items()},
            "transitions": int(df["transitions"].sum()),
            "transition_counts": dict(ex["transition_counts"]),
        }
        indicators["hours_islanded"] = float(df["island_s"].sum() / 3600.0)
        indicators["hours_unserved"] = float(df["unserved_s"].sum() / 3600.0)
        power["unserved_peak"] = float(df["unserved_max_kw"].max())  # 步内分段峰值，其余峰值仍为步平均
        out["substep"] = {
            "steps_with_segments": int((df["n_segments"] > 1).sum()),
            "unserved_events": int(ex["unserved_events"]),
            "unserved_event_max_s": float(ex["unserved_event_max_s"]),
        }

    fc = cfg.forecast
    if fc.horizon_h > 0:
        out["forecast"] = {
            "horizon_h": fc.horizon_h, "horizon_steps": int(round(fc.horizon_h / dt)),
            "source": fc.source, "grid": fc.grid,
        }
        if ex.get("forecast_mae_kw"):
            out["forecast"]["mae_kw"] = dict(ex["forecast_mae_kw"])
    return out


def format_summary(s: dict[str, Any]) -> str:
    def fmt(v: Any) -> str:
        if v is None:
            return "n/a"
        if isinstance(v, (str, dict, int)):
            return str(v)
        return f"{v:,.4f}" if abs(v) < 10 else f"{v:,.1f}"

    lines = [f"算例: {s['name']}  步数 {s['steps']}  步长 {s['dt_h']} h  时长 {s['duration_h']:.0f} h"]
    blocks = (("电量 [kWh]", "energy_kwh"), ("冷量 [kWhth]", "thermal_kwhth"), ("功率 [kW]", "power_kw"),
              ("指标", "indicators"), ("UPS", "ups"), ("步内分段", "substep"), ("预测", "forecast"))
    for title, key in blocks:
        if key in s:
            lines.append(f"\n== {title} ==")
            lines += [f"  {k:<30}{fmt(v):>18}" for k, v in s[key].items()]
    lines.append("\n== 状态时长 [h] ==")
    lines += [f"  {k:<30}{fmt(v):>18}" for k, v in s["states"]["hours"].items()]
    lines.append(f"  {'状态切换次数':<26}{s['states']['transitions']:>18}")
    lines.append(f"\n平衡闭合校验: 最大残差 {s['check']['max_abs_balance_residual_kw']:.2e} kW")
    if "max_abs_thermal_residual_kwth" in s["check"]:
        lines.append(f"热平衡闭合校验: 最大残差 {s['check']['max_abs_thermal_residual_kwth']:.2e} kWth")
    return "\n".join(lines)
