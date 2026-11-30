"""时序功率平衡引擎（准稳态、单母线、有功）。

每步在交流母线上满足：
    pv + wind + bess_dis + grid_import + genset
        = load_served + bess_ch + grid_export + dump
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

import numpy as np
import pandas as pd

from .config import SystemConfig
from .fsm import Directive, Observation, StateMachine, build_state_machine

EPS = 1e-9
_CORE_COLS = {"timestamp", "pv_kw", "pv_pu", "wind_kw", "wind_pu", "load_kw", "load_pu", "grid_available"}


@dataclass
class SimulationResult:
    config: SystemConfig
    timeseries: pd.DataFrame
    dt_h: float


def _series(df: pd.DataFrame, name: str, base_kw: float, required: bool) -> np.ndarray:
    if f"{name}_kw" in df:
        out = df[f"{name}_kw"].to_numpy(float)
    elif f"{name}_pu" in df:
        out = df[f"{name}_pu"].to_numpy(float) * base_kw
    elif required:
        raise ValueError(f"时序数据缺少 {name}_kw 或 {name}_pu 列")
    else:
        return np.zeros(len(df))
    if np.isnan(out).any() or (out < 0).any():
        raise ValueError(f"时序 {name} 含缺失值或负值")
    return out


def _resolve_dt(cfg: SystemConfig, df: pd.DataFrame) -> tuple[float, Any]:
    ts = pd.to_datetime(df["timestamp"]) if "timestamp" in df else None
    if ts is not None and len(ts) > 1:
        diffs = ts.diff().dropna().dt.total_seconds().to_numpy() / 3600.0
        if not np.allclose(diffs, diffs[0], atol=1e-6):
            raise ValueError("时间戳步长不均匀")
        if cfg.dt_h is not None and abs(cfg.dt_h - diffs[0]) > 1e-6:
            raise ValueError(f"time.dt_h={cfg.dt_h} 与时间戳步长 {diffs[0]} h 不一致")
        return float(diffs[0]), ts
    if cfg.dt_h is None:
        raise ValueError("无时间戳时必须在配置中给出 time.dt_h")
    return float(cfg.dt_h), ts


def simulate(
    cfg: SystemConfig,
    data: pd.DataFrame | None = None,
    state_machine: StateMachine | Mapping[str, Any] | None = None,
) -> SimulationResult:
    """运行时序平衡测算。

    data: 时序表，列 pv_kw|pv_pu、wind_kw|wind_pu、load_kw|load_pu（必需）、
          grid_available（可选 0/1）、timestamp（可选），其余列作为 signals 透传给状态机。
    state_machine: 状态机对象或配置 dict；None 时用 cfg.state_machine。
    """
    cfg.validate()
    if data is None:
        if not cfg.timeseries_path:
            raise ValueError("未提供时序数据")
        data = pd.read_csv(cfg.timeseries_path)
    dt, ts = _resolve_dt(cfg, data)
    n = len(data)
    pv_a = _series(data, "pv", cfg.pv_capacity_kw, False)
    wd_a = _series(data, "wind", cfg.wind_capacity_kw, False)
    load = _series(data, "load", cfg.load_peak_kw, True)
    grid_ok = (
        data["grid_available"].to_numpy(float) > 0.5 if "grid_available" in data else np.ones(n, bool)
    ) & cfg.grid.connected
    sig_cols = [c for c in data.columns if c not in _CORE_COLS]
    sig = data[sig_cols].to_dict("records") if sig_cols else [{}] * n

    fsm = build_state_machine(cfg.state_machine if state_machine is None else state_machine)
    fsm.reset(cfg)

    b, g, gen = cfg.bess, cfg.grid, cfg.genset
    tiers = sorted(cfg.tiers, key=lambda t: -t.priority)  # 先切最不重要的
    tier_names = {t.name for t in cfg.tiers}
    energy = b.soc_init * b.e_rated_kwh
    rows: list[dict[str, Any]] = []
    prev: dict[str, Any] = {}
    prev_state: str | None = None

    for k in range(n):
        energy *= 1.0 - b.self_discharge_per_h * dt
        soc = energy / b.e_rated_kwh if b.e_rated_kwh > 0 else 0.0
        d: Directive = fsm.step(Observation(
            step=k, timestamp=None if ts is None else ts.iloc[k], dt_h=dt,
            pv_avail_kw=pv_a[k], wind_avail_kw=wd_a[k], load_demand_kw=load[k], soc=soc,
            grid_available=bool(grid_ok[k]), prev_state=prev_state, prev=prev, signals=sig[k],
        ))
        bad = set(d.shed_tiers) - tier_names
        if bad:
            raise ValueError(f"第 {k} 步 shed_tiers 含未定义的负荷分级: {sorted(bad)}")

        # --- 本步约束 ---
        connected = bool(grid_ok[k]) and d.grid_connected
        imp_lim = min(g.import_limit_kw, d.import_limit_kw if d.import_limit_kw is not None else np.inf)
        exp_lim = min(g.export_limit_kw, d.export_limit_kw if d.export_limit_kw is not None else np.inf)
        if not connected:
            imp_lim = exp_lim = 0.0
        e_min = max(b.soc_min, d.soc_min if d.soc_min is not None else 0.0) * b.e_rated_kwh
        e_max = min(b.soc_max, d.soc_max if d.soc_max is not None else 1.0) * b.e_rated_kwh
        dis_cap = max(0.0, min(b.p_discharge_max_kw, (energy - e_min) * b.eta_discharge / dt))
        ch_cap = max(0.0, min(b.p_charge_max_kw, (e_max - energy) / (b.eta_charge * dt)))

        # --- 负荷：先执行状态机的主动切除 ---
        shed = {t.name: (load[k] * t.share if t.name in d.shed_tiers else 0.0) for t in tiers}
        forced = sum(shed.values())
        dem = load[k] - forced
        re = pv_a[k] + wd_a[k]
        net = dem - re

        # --- 储能功率 p_b（正 = 放电）---
        if d.bess_mode == "auto":
            p_b = min(net, dis_cap) if net > 0 else -min(-net, ch_cap)
        elif d.bess_mode == "idle":
            p_b = 0.0
        else:
            tgt = d.bess_setpoint_kw
            if tgt >= 0:  # 放电不得造成弃电
                p_b = min(tgt, dis_cap, max(0.0, net + exp_lim))
            else:
                src = max(0.0, -net)
                if d.allow_grid_charge:
                    src += max(0.0, imp_lim - max(0.0, net))
                p_b = -min(-tgt, ch_cap, src)

        # --- 余量由电网 / 备用电源 / 弃电 / 切负荷平衡 ---
        r = net - p_b
        p_imp = p_exp = p_gen = curtail = dump = unserved = 0.0
        if r > EPS:
            p_imp = min(r, imp_lim)
            r -= p_imp
            if r > EPS and d.genset_enabled and gen.p_max_kw > 0:
                p_gen = min(max(r, gen.p_min_kw), gen.p_max_kw)
                excess = max(0.0, p_gen - r)
                r = max(0.0, r - p_gen)
                if excess > EPS:  # 最小技术出力顶出的多余功率：储能吸收 → 弃风光 → 假负载
                    absorb = min(excess, p_b + ch_cap)
                    p_b -= absorb
                    excess -= absorb
                    curtail = min(excess, re)
                    dump = excess - curtail
            unserved = r if r > EPS else 0.0
        elif r < -EPS:
            p_exp = min(-r, exp_lim)
            curtail = -r - p_exp

        # 缺额按优先级切负荷
        rem = unserved
        for t in tiers:
            room = load[k] * t.share - shed[t.name]
            cut = min(rem, room)
            shed[t.name] += cut
            rem -= cut

        # --- 储能能量更新 ---
        p_ch, p_dis = max(0.0, -p_b), max(0.0, p_b)
        energy += (p_ch * b.eta_charge - p_dis / b.eta_discharge) * dt
        loss = (p_ch * (1 - b.eta_charge) + p_dis * (1 / b.eta_discharge - 1)) * dt

        f = 1.0 - curtail / re if re > EPS else 0.0  # 弃电按可用出力比例分摊
        served = dem - unserved
        gen_room = (gen.p_max_kw - p_gen) if d.genset_enabled else 0.0
        reserve = (dis_cap - p_dis) + (imp_lim - p_imp) + gen_room
        row = {
            "state": d.state, "grid_connected": connected,
            "pv_avail_kw": pv_a[k], "wind_avail_kw": wd_a[k],
            "pv_kw": pv_a[k] * f, "wind_kw": wd_a[k] * f, "curtail_kw": curtail,
            "load_demand_kw": load[k], "load_served_kw": served,
            "shed_forced_kw": forced, "unserved_kw": unserved,
            **{f"shed_{t.name}_kw": shed[t.name] for t in cfg.tiers},
            "bess_charge_kw": p_ch, "bess_discharge_kw": p_dis,
            "soc": energy / b.e_rated_kwh if b.e_rated_kwh > 0 else 0.0,
            "bess_loss_kwh": loss,
            "grid_import_kw": p_imp, "grid_export_kw": p_exp,
            "genset_kw": p_gen, "dump_kw": dump,
            "reserve_kw": reserve,
            "reserve_short_kw": max(0.0, cfg.reserve_requirement_pu * served - reserve),
        }
        row["balance_residual_kw"] = (
            row["pv_kw"] + row["wind_kw"] + p_dis + p_imp + p_gen - served - p_ch - p_exp - dump
        )
        rows.append(row)
        prev, prev_state = row, d.state

    out = pd.DataFrame(rows)
    if ts is not None:
        out.insert(0, "timestamp", ts.to_numpy())
    return SimulationResult(config=cfg, timeseries=out, dt_h=dt)
