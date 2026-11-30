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
        "hours_islanded": float((~df["grid_connected"]).sum() * dt),
        "hours_reserve_short": float((df["reserve_short_kw"] > 1e-6).sum() * dt),
        # 等效满充放次数 = 电芯侧放电量 / 额定能量
        "bess_equivalent_full_cycles": _ratio(dis / b.eta_discharge, b.e_rated_kwh),
        "soc_min": float(df["soc"].min()), "soc_max": float(df["soc"].max()),
        "soc_end": float(df["soc"].iloc[-1]),
    }
    return {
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


def format_summary(s: dict[str, Any]) -> str:
    def fmt(v: Any) -> str:
        if v is None:
            return "n/a"
        return f"{v:,.4f}" if abs(v) < 10 else f"{v:,.1f}"

    lines = [f"算例: {s['name']}  步数 {s['steps']}  步长 {s['dt_h']} h  时长 {s['duration_h']:.0f} h"]
    for title, key in (("电量 [kWh]", "energy_kwh"), ("功率 [kW]", "power_kw"), ("指标", "indicators")):
        lines.append(f"\n== {title} ==")
        lines += [f"  {k:<30}{fmt(v):>18}" for k, v in s[key].items()]
    lines.append("\n== 状态时长 [h] ==")
    lines += [f"  {k:<30}{fmt(v):>18}" for k, v in s["states"]["hours"].items()]
    lines.append(f"  {'状态切换次数':<26}{s['states']['transitions']:>18}")
    lines.append(f"\n平衡闭合校验: 最大残差 {s['check']['max_abs_balance_residual_kw']:.2e} kW")
    return "\n".join(lines)
