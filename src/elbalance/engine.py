"""时序功率平衡引擎（准稳态、单母线、有功）。

每个区间（整步，或步内分段）在交流母线上满足：
    pv + wind + bess_dis + grid_import + genset + ups_dis
        = load_served + bess_ch + ups_ch + grid_export + dump
it_cooling 模式下同时满足热平衡（冷量 kWth）：
    IT 发热 + 蓄冷充冷 = 机组排热 + 蓄冷放冷 + 未排出热量
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping

import numpy as np
import pandas as pd

from .config import SystemConfig
from .fsm import Directive, Observation, StateMachine, build_state_machine

EPS = 1e-9
TOL_S = 1e-3  # 分段时长校验容差 [s]
_CORE_COLS = {"timestamp", "pv_kw", "pv_pu", "wind_kw", "wind_pu", "load_kw", "load_pu", "grid_available"}
_SUBSTEP_COLS = ["n_segments", "transitions", "island_s", "unserved_s", "unserved_max_kw"]
_LAST = {"state", "grid_connected", "soc", "tes_soc", "ups_soc"}  # 聚合时取末段（步末）值


@dataclass
class SimulationResult:
    config: SystemConfig
    timeseries: pd.DataFrame
    dt_h: float
    segments: pd.DataFrame | None = None  # 多分段步的逐段明细；没有多分段步时为 None
    extras: dict = field(default_factory=dict)  # 状态秒数、转移计数、失负荷/UPS 事件统计、预测误差


class _Stores:
    """跨区间传递的储能状态：BESS 电芯能量 [kWh]、热缓冲冷量 [kWhth]、UPS 电量 [kWh]。"""

    __slots__ = ("e_b", "e_t", "e_u")


def _series(df: pd.DataFrame, name: str, base_kw: float, required: bool, prefix: str = "") -> np.ndarray:
    if f"{prefix}{name}_kw" in df:
        out = df[f"{prefix}{name}_kw"].to_numpy(float)
    elif f"{prefix}{name}_pu" in df:
        out = df[f"{prefix}{name}_pu"].to_numpy(float) * base_kw
    elif required:
        raise ValueError(f"时序数据缺少 {prefix}{name}_kw 或 {prefix}{name}_pu 列")
    else:
        return np.zeros(len(df))
    if np.isnan(out).any() or (out < 0).any():
        raise ValueError(f"时序 {prefix}{name} 含缺失值或负值")
    return out


def _has(df: pd.DataFrame, name: str) -> bool:
    return f"{name}_kw" in df or f"{name}_pu" in df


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


def _steps(hours: float, dt: float, what: str) -> int:
    n = int(round(hours / dt))
    if abs(n * dt - hours) > 1e-9:
        raise ValueError(f"{what}={hours} h 须为步长 {dt} h 的整数倍")
    return n


def _balance(cfg: SystemConfig, tiers: list, d: Directive, tau: float, pv: float, wd: float,
             load: float, p_it: float, e_c: float, grid_ok: bool, st: _Stores) -> dict[str, Any]:
    """求解一个长度为 tau [h] 的准稳态区间，更新 st，返回结果行。

    load 为聚合负荷（aggregate）或其他负荷（it_cooling）；p_it 为 IT 功率；e_c 为当步制冷单位电耗。
    """
    b, g, gen = cfg.bess, cfg.grid, cfg.genset
    energy = st.e_b
    thermal = cfg.load_model == "it_cooling"
    ups = cfg.ups.e_kwh > 0

    # --- K1 本区间约束 ---
    connected = bool(grid_ok and d.grid_connected)
    imp_lim = min(g.import_limit_kw, d.import_limit_kw if d.import_limit_kw is not None else np.inf)
    exp_lim = min(g.export_limit_kw, d.export_limit_kw if d.export_limit_kw is not None else np.inf)
    if not connected:
        imp_lim = exp_lim = 0.0
    e_min = max(b.soc_min, d.soc_min if d.soc_min is not None else 0.0) * b.e_rated_kwh
    e_max = min(b.soc_max, d.soc_max if d.soc_max is not None else 1.0) * b.e_rated_kwh
    dis_cap = max(0.0, min(b.p_discharge_max_kw, (energy - e_min) * b.eta_discharge / tau))
    ch_cap = max(0.0, min(b.p_charge_max_kw, (e_max - energy) / (b.eta_charge * tau)))

    # --- K2/K3 各分级需求与制冷计划 ---
    dem_t = {t.name: load * t.share for t in tiers}
    p_cool = 0.0
    if thermal:
        tes = cfg.cooling.tes
        aux = cfg.cooling.aux_kwe_per_kwth
        ke = e_c - aux  # 蓄冷每放 1 kWth 节省的电功率
        dem_t["it"] = p_it
        heat = cfg.it.heat_pu * (0.0 if "it" in d.shed_tiers else p_it)  # 计划排热量 [kWth]
        q_dis_cap = max(0.0, min(tes.q_discharge_max_kwth, st.e_t / tau))
        q_ch_cap = max(0.0, min(tes.q_charge_max_kwth, (tes.e_rated_kwhth - st.e_t) / tau))
        q = 0.0  # 蓄冷计划流量，正 = 放冷
        if d.tes_mode == "setpoint":
            q = max(-q_ch_cap, min(d.tes_setpoint_kwth, q_dis_cap, heat))
        p_cool = aux * heat + ke * (heat - q)
        dem_t["cooling"] = p_cool
    cool_forced = thermal and "cooling" in d.shed_tiers

    # --- K4 状态机主动切除；UPS 回充请求 ---
    shed = {t.name: (dem_t[t.name] if t.name in d.shed_tiers else 0.0) for t in tiers}
    forced = sum(shed.values())
    p_uc = min(cfg.ups.recharge_kw, max(0.0, cfg.ups.e_kwh - st.e_u) / tau) if ups else 0.0

    dem = load - forced
    if thermal:
        dem += p_it + p_cool
    if ups:
        dem += p_uc
    re = pv + wd
    re_cap = re if d.re_enabled else 0.0
    net = dem - re_cap

    # --- K5 储能功率 p_b（正 = 放电），余量由电网 / 备用电源 / 弃电平衡 ---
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
                absorb = 0.0 if d.bess_mode == "idle" else min(excess, p_b + ch_cap)  # idle = 闭锁，不吸收
                p_b -= absorb
                excess -= absorb
                curtail = min(excess, re_cap)
                dump = excess - curtail
        unserved = r if r > EPS else 0.0
    elif r < -EPS:
        p_exp = min(-r, exp_lim)
        curtail = -r - p_exp
    deficit = unserved > 0.0

    # --- K6 缺额处理：停 UPS 回充 → 蓄冷放冷 → 按优先级切负荷 → UPS 桥接 ---
    # 此时所有允许的电源均已到限值，负荷每减 x，缺额恰好减 x
    if deficit and (ups or thermal):
        x = min(unserved, p_uc)
        p_uc -= x
        unserved -= x
        if thermal and unserved > EPS and ke > EPS and not cool_forced:
            dq = min(unserved / ke, min(q_dis_cap, heat) - q)
            if dq > 0:
                q += dq
                p_cool -= ke * dq
                unserved -= ke * dq
                dem_t["cooling"] = p_cool
        if unserved <= EPS:
            unserved = 0.0
    rem = unserved
    for t in tiers:  # tiers 已按"先切最不重要"排序
        cut = min(rem, dem_t[t.name] - shed[t.name])
        shed[t.name] += cut
        rem -= cut
    p_ud = 0.0
    if ups and unserved > 0.0:  # UPS 只桥接缺额切除，不桥接主动切除
        cuts = {n: shed[n] - (dem_t[n] if n in d.shed_tiers else 0.0) for n in cfg.ups.tiers}
        u = sum(cuts.values())
        p_ud = min(u, st.e_u / tau)
        if p_ud > EPS:
            for n in cuts:
                shed[n] -= p_ud * cuts[n] / u
            unserved -= p_ud
            if unserved < EPS:
                unserved = 0.0
        else:
            p_ud = 0.0

    # --- K7 热缓冲用余量回充：弃电 → 假负载 → 上网电量 → 下网裕度；不动储能和备用电源 ---
    if thermal and not deficit and d.tes_mode == "auto" and not cool_forced and ke > EPS and q_ch_cap > EPS:
        need = ke * q_ch_cap
        x = min(need, curtail)
        curtail -= x
        got = x
        x = min(need - got, dump)
        dump -= x
        got += x
        x = min(need - got, p_exp)
        p_exp -= x
        got += x
        if connected:
            x = min(need - got, imp_lim - p_imp)
            p_imp += x
            got += x
        if got > 0:
            q -= got / ke
            p_cool += got
            dem_t["cooling"] = p_cool
    curtail += re - re_cap  # 脱网的风光记为弃电

    # --- K8 热平衡结算 ---
    if thermal:
        it_served = p_it - shed["it"]  # 含 UPS 桥接部分
        q_act = cfg.it.heat_pu * it_served
        if cool_forced:
            phi = 0.0
        else:
            phi = 1.0 - shed["cooling"] / p_cool if p_cool > EPS else 1.0  # 制冷实供比例
        # 机组排热不超过"实际发热 + 蓄冷可充量"，保证热平衡在任何切除组合下都闭合
        q_plant = min(phi * (heat - q), q_act + q_ch_cap)
        gap = q_act - q_plant
        tes_dis = tes_ch = short = 0.0
        if gap >= 0:
            tes_dis = min(gap, q_dis_cap)
            short = gap - tes_dis
        else:
            tes_ch = min(-gap, q_ch_cap)
        st.e_t = min(tes.e_rated_kwhth, max(0.0, st.e_t + (tes_ch - tes_dis) * tau))

    # --- K9 储能更新与结果行 ---
    p_ch, p_dis = max(0.0, -p_b), max(0.0, p_b)
    energy += (p_ch * b.eta_charge - p_dis / b.eta_discharge) * tau
    st.e_b = energy
    loss = (p_ch * (1 - b.eta_charge) + p_dis * (1 / b.eta_discharge - 1)) * tau
    if ups:
        st.e_u = min(cfg.ups.e_kwh, max(0.0, st.e_u + (p_uc - p_ud) * tau))

    f = 1.0 - curtail / re if re > EPS else 0.0  # 弃电按可用出力比例分摊
    if thermal or ups:
        demand = load + p_it + p_cool if thermal else load
        served = demand - forced - unserved
    else:  # 与 v0.1 相同的运算次序，保证旧算例输出逐位一致
        demand = load
        served = dem - unserved
    gen_room = (gen.p_max_kw - p_gen) if d.genset_enabled else 0.0
    reserve = (dis_cap - p_dis) + (imp_lim - p_imp) + gen_room
    row = {
        "state": d.state, "grid_connected": connected,
        "pv_avail_kw": pv, "wind_avail_kw": wd,
        "pv_kw": pv * f, "wind_kw": wd * f, "curtail_kw": curtail,
        "load_demand_kw": demand, "load_served_kw": served,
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
    residual = row["pv_kw"] + row["wind_kw"] + p_dis + p_imp + p_gen - served - p_ch - p_exp - dump
    if ups:
        row.update(ups_charge_kw=p_uc, ups_discharge_kw=p_ud, ups_soc=st.e_u / cfg.ups.e_kwh)
        residual += p_ud - p_uc
    if thermal:
        row.update(
            it_demand_kw=p_it, it_served_kw=it_served,
            cooling_nominal_kw=e_c * cfg.it.heat_pu * p_it, cooling_demand_kw=p_cool,
            cooling_kwe_per_kwth=e_c, heat_load_kwth=q_act, plant_kwth=q_plant,
            tes_charge_kwth=tes_ch, tes_discharge_kwth=tes_dis,
            tes_soc=st.e_t / tes.e_rated_kwhth if tes.e_rated_kwhth > 0 else 0.0,
            cooling_short_kwth=short,
            thermal_residual_kwth=q_act + tes_ch - q_plant - tes_dis - short,
        )
    row["balance_residual_kw"] = residual
    return row


def _aggregate(rows: list[dict[str, Any]], taus: list[float]) -> dict[str, Any]:
    """把一步内各分段的结果按时间加权合成一行。平衡对功率是线性的，加权平均后仍严格闭合。"""
    total = sum(taus)
    out: dict[str, Any] = {}
    for key in rows[-1]:
        if key in _LAST:
            out[key] = rows[-1][key]
        elif key == "bess_loss_kwh":
            out[key] = sum(r[key] for r in rows)
        elif key == "reserve_kw":
            out[key] = min(r[key] for r in rows)
        elif key == "reserve_short_kw":
            out[key] = max(r[key] for r in rows)
        else:
            out[key] = sum(r[key] * t for r, t in zip(rows, taus)) / total
    return out


def _segments(out: Directive | list[Directive], dt_s: float, k: int) -> list[tuple[Directive, float]]:
    """把状态机返回值规范化为 [(指令, 时长 s)]，时长之和恰为步长。"""
    for d in out if isinstance(out, list) else [out]:
        # Directive 是可变对象，状态机可能复用并改写 duration_s，这里在引擎边界重新校验
        if d.duration_s is not None and not (math.isfinite(d.duration_s) and d.duration_s >= 0):
            raise ValueError(f"第 {k} 步：duration_s 须为有限非负数，得到 {d.duration_s!r}")
    if not isinstance(out, list):
        if out.duration_s is not None and abs(out.duration_s - dt_s) > TOL_S:
            raise ValueError(f"第 {k} 步：单一指令的 duration_s 须为空或等于步长 {dt_s} s")
        return [(out, dt_s)]
    used = 0.0
    segs = []
    for d in out[:-1]:
        if d.duration_s is None:
            raise ValueError(f"第 {k} 步：除最后一段外，每个分段都须给出 duration_s")
        used += d.duration_s
        segs.append((d, d.duration_s))
    if used > dt_s + TOL_S:
        raise ValueError(f"第 {k} 步：分段时长之和 {used} s 超过步长 {dt_s} s")
    rest = max(0.0, dt_s - used)
    last = out[-1]
    if last.duration_s is not None and abs(last.duration_s - rest) > TOL_S:
        raise ValueError(f"第 {k} 步：最后一段 duration_s={last.duration_s} s 与剩余时长 {rest} s 不符")
    segs.append((last, rest))
    return segs


def simulate(
    cfg: SystemConfig,
    data: pd.DataFrame | None = None,
    state_machine: StateMachine | Mapping[str, Any] | None = None,
) -> SimulationResult:
    """运行时序平衡测算。

    data: 时序表。aggregate 模式：load_kw|load_pu（必需）；it_cooling 模式：it_kw|it_pu（必需）、
          other_kw|other_pu、ambient_c。两种模式通用：pv_kw|pv_pu、wind_kw|wind_pu、grid_available（0/1）、
          timestamp；启用 forecast.source=columns 时另需 fc_* 列。其余列作为 signals 透传给状态机。
    state_machine: 状态机对象或配置 dict；None 时用 cfg.state_machine。
    """
    cfg.validate()
    if data is None:
        if not cfg.timeseries_path:
            raise ValueError("未提供时序数据")
        data = pd.read_csv(cfg.timeseries_path)
    dt, ts = _resolve_dt(cfg, data)
    dt_s = dt * 3600.0
    n = len(data)
    thermal = cfg.load_model == "it_cooling"
    ups = cfg.ups.e_kwh > 0
    core = set(_CORE_COLS)

    # --- 时序输入 ---
    pv_a = _series(data, "pv", cfg.pv_capacity_kw, False)
    wd_a = _series(data, "wind", cfg.wind_capacity_kw, False)
    amb = None
    if thermal:
        if _has(data, "load"):
            raise ValueError("it_cooling 模式下不接受 load_kw/load_pu（会重复计入），请改用 other_kw/other_pu")
        load = _series(data, "other", cfg.load_peak_kw, False)
        it = _series(data, "it", cfg.it.peak_kw, True)
        curve = np.asarray(cfg.cooling.kwe_per_kwth, float)

        def unit_power(temp: np.ndarray | None) -> np.ndarray:
            if len(curve) == 1 or temp is None:
                return np.full(n, curve[0, 1])
            return np.interp(temp, curve[:, 0], curve[:, 1])

        if "ambient_c" in data:
            amb = data["ambient_c"].to_numpy(float)
            if np.isnan(amb).any():
                raise ValueError("时序 ambient_c 含缺失值")
        elif len(curve) > 1:
            raise ValueError("制冷曲线多于一点时，时序数据必须含 ambient_c 列")
        e_c = unit_power(amb)
        cool_nom = e_c * cfg.it.heat_pu * it
        total = load + it + cool_nom
        core |= {"other_kw", "other_pu", "it_kw", "it_pu", "ambient_c"}
    else:
        load = _series(data, "load", cfg.load_peak_kw, True)
        it = e_c = np.zeros(n)
        total = load
    grid_ok = (
        data["grid_available"].to_numpy(float) > 0.5 if "grid_available" in data else np.ones(n, bool)
    ) & cfg.grid.connected

    # --- 预测窗口的基础数组（引擎自身不使用预测，平衡始终按实际值）---
    fc = cfg.forecast
    horizon = _steps(fc.horizon_h, dt, "forecast.horizon_h")
    fc_arr: dict[str, np.ndarray] = {}
    fc_sig: dict[str, np.ndarray] = {}
    fc_grid = None
    fc_mae: dict[str, float] = {}
    lag_off = None
    if horizon:
        if fc.source == "columns":
            def fcol(name: str, base: float) -> np.ndarray:
                core.update({f"fc_{name}_kw", f"fc_{name}_pu"})
                return _series(data, name, base, True, prefix="fc_") if _has(data, name) else np.zeros(n)

            f_pv, f_wd = fcol("pv", cfg.pv_capacity_kw), fcol("wind", cfg.wind_capacity_kw)
            if thermal:
                f_ld, f_it = fcol("other", cfg.load_peak_kw), fcol("it", cfg.it.peak_kw)
                f_amb = None
                if amb is not None:  # 与其他 fc_* 列同一规则：实际列存在则预测列必需
                    if "fc_ambient_c" not in data or data["fc_ambient_c"].isna().any():
                        raise ValueError("forecast.source=columns 需要无缺失的 fc_ambient_c 列")
                    f_amb = data["fc_ambient_c"].to_numpy(float)
                    core.add("fc_ambient_c")
            else:
                f_ld = fcol("load", cfg.load_peak_kw)
        else:
            f_pv, f_wd, f_ld = pv_a, wd_a, load
            if thermal:
                f_it, f_amb = it, amb
            if fc.source == "persistence":
                lag = _steps(fc.persistence_lag_h, dt, "forecast.persistence_lag_h")
                lead = np.arange(1, horizon + 1)
                # 目标步 k+i 取 lag 整数倍之前、且不晚于当前步的最近一个实际值
                lag_off = lead - lag * -(-lead // lag) if lag else np.zeros(horizon, int)
        fc_arr = {"pv_avail_kw": f_pv, "wind_avail_kw": f_wd}
        if thermal:
            f_cool = unit_power(f_amb) * cfg.it.heat_pu * f_it
            fc_arr.update(load_demand_kw=f_ld + f_it + f_cool, it_demand_kw=f_it, cooling_demand_kw=f_cool)
            if f_amb is not None:
                fc_arr["ambient_c"] = f_amb
        else:
            fc_arr["load_demand_kw"] = f_ld
        if fc.source == "columns":
            actual = {"pv_avail_kw": pv_a, "wind_avail_kw": wd_a, "load_demand_kw": total}
            fc_mae = {key: float(np.abs(fc_arr[key] - a).mean()) for key, a in actual.items()}
        if fc.grid == "perfect":
            fc_grid = grid_ok
        elif fc.grid == "columns":
            if "fc_grid_available" not in data or data["fc_grid_available"].isna().any():
                raise ValueError("forecast.grid=columns 需要无缺失的 fc_grid_available 列")
            fc_grid = (data["fc_grid_available"].to_numpy(float) > 0.5) & cfg.grid.connected
            core.add("fc_grid_available")
        for name in fc.signals:
            if name not in data or name in core:
                raise ValueError(f"forecast.signals 中的 {name!r} 不是时序数据里的 signals 列")
            src_col = f"fc_{name}" if f"fc_{name}" in data else name
            fc_sig[name] = data[src_col].to_numpy()
            core.add(f"fc_{name}")

    sig_cols = [c for c in data.columns if c not in core]
    sig = data[sig_cols].to_dict("records") if sig_cols else [{} for _ in range(n)]

    fsm = build_state_machine(cfg.state_machine if state_machine is None else state_machine)
    fsm.reset(cfg)

    b, tes = cfg.bess, cfg.cooling.tes
    tiers = sorted(cfg.tiers, key=lambda t: -t.priority)  # 先切最不重要的；同优先级保持配置顺序
    tier_names = {t.name for t in cfg.tiers}
    st = _Stores()
    st.e_b = b.soc_init * b.e_rated_kwh
    st.e_t = tes.soc_init * tes.e_rated_kwhth if thermal else 0.0
    st.e_u = cfg.ups.e_kwh  # UPS 初始为满
    rows: list[dict[str, Any]] = []
    seg_rows: list[dict[str, Any]] = []
    prev: dict[str, Any] = {}
    prev_state: str | None = None
    substep = bool(getattr(fsm, "transitions", None))
    state_s: dict[str, float] = {}
    trans: dict[str, int] = {}
    ev = {"unserved_events": 0, "unserved_event_max_s": 0.0,
          "ups_events": 0, "ups_event_max_s": 0.0, "ups_event_max_kwh": 0.0, "ups_soc_min": 1.0}
    run_uns = run_ups_s = run_ups_e = 0.0  # 当前连续失负荷 / UPS 放电事件的累计量，可跨步

    for k in range(n):
        st.e_b *= 1.0 - b.self_discharge_per_h * dt
        if thermal:
            st.e_t *= 1.0 - tes.loss_per_h * dt
        fcast: dict[str, Any] = {}
        if horizon:
            m = min(horizon, n - 1 - k)
            if lag_off is not None:
                idx = k + lag_off[:m]
                idx[idx < 0] = k
                fcast = {key: a[idx].tolist() for key, a in fc_arr.items()}
            else:
                fcast = {key: a[k + 1:k + 1 + m].tolist() for key, a in fc_arr.items()}
            if fc_grid is not None:
                fcast["grid_available"] = fc_grid[k + 1:k + 1 + m].tolist()
            if fc_sig:
                fcast["signals"] = {key: a[k + 1:k + 1 + m].tolist() for key, a in fc_sig.items()}
        obs = Observation(
            step=k, timestamp=None if ts is None else ts.iloc[k], dt_h=dt,
            pv_avail_kw=pv_a[k], wind_avail_kw=wd_a[k], load_demand_kw=total[k],
            soc=st.e_b / b.e_rated_kwh if b.e_rated_kwh > 0 else 0.0,
            grid_available=bool(grid_ok[k]), prev_state=prev_state, prev=dict(prev), signals=sig[k], forecast=fcast,
        )
        if thermal:
            obs.it_demand_kw, obs.cooling_demand_kw = it[k], cool_nom[k]
            obs.ambient_c = None if amb is None else amb[k]
            obs.tes_soc = st.e_t / tes.e_rated_kwhth if tes.e_rated_kwhth > 0 else None
        if ups:
            obs.ups_soc = st.e_u / cfg.ups.e_kwh

        ret = fsm.step(obs)
        if isinstance(ret, list):  # 状态机用过分段列表（哪怕只有一段）即输出步内分段统计
            substep = True
        segs = _segments(ret, dt_s, k)
        for d, _ in segs:
            bad = set(d.shed_tiers) - tier_names
            if bad:
                raise ValueError(f"第 {k} 步 shed_tiers 含未定义的负荷分级: {sorted(bad)}")

        args = (pv_a[k], wd_a[k], load[k], it[k], e_c[k], bool(grid_ok[k]), st)
        if len(segs) == 1:
            row = _balance(cfg, tiers, segs[0][0], dt, *args)
            parts, durs = [row], [dt_s]
        else:
            substep = True
            parts, durs = [], []
            for d, dur in segs:
                if dur > 0.0:  # 零时长分段只计入状态转移，不做平衡
                    parts.append(_balance(cfg, tiers, d, dur / 3600.0, *args))
                    durs.append(dur)
            row = _aggregate(parts, durs)
            row["state"] = segs[-1][0].state
            seg_rows += [{"step": k, "seg": i, "duration_s": dur, **p} for i, (p, dur) in enumerate(zip(parts, durs))]

        # --- 状态与事件统计（按秒）---
        n_tr, last_state = 0, prev_state
        for d, dur in segs:
            state_s[d.state] = state_s.get(d.state, 0.0) + dur
            if last_state is not None and d.state != last_state:
                n_tr += 1
                key = f"{last_state}->{d.state}"
                trans[key] = trans.get(key, 0) + 1
            last_state = d.state
        island_s = uns_s = uns_max = 0.0
        for p, dur in zip(parts, durs):
            if not p["grid_connected"]:
                island_s += dur
            if p["unserved_kw"] > 1e-6:
                uns_s += dur
                uns_max = max(uns_max, p["unserved_kw"])
                if run_uns == 0.0:
                    ev["unserved_events"] += 1
                run_uns += dur
                ev["unserved_event_max_s"] = max(ev["unserved_event_max_s"], run_uns)
            else:
                run_uns = 0.0
            if ups:
                ev["ups_soc_min"] = min(ev["ups_soc_min"], p["ups_soc"])  # 含步内分段末的最低值
                if p["ups_discharge_kw"] > 1e-6:
                    if run_ups_s == 0.0:
                        ev["ups_events"] += 1
                    run_ups_s += dur
                    run_ups_e += p["ups_discharge_kw"] * dur / 3600.0
                    ev["ups_event_max_s"] = max(ev["ups_event_max_s"], run_ups_s)
                    ev["ups_event_max_kwh"] = float(max(ev["ups_event_max_kwh"], run_ups_e))
                else:
                    run_ups_s = run_ups_e = 0.0
        row["n_segments"], row["transitions"] = len(parts), n_tr
        row["island_s"], row["unserved_s"], row["unserved_max_kw"] = island_s, uns_s, uns_max
        rows.append(row)
        prev, prev_state = row, row["state"]

    out = pd.DataFrame(rows)
    if not substep:  # 未用到步内分段时不输出相关列，保持 v0.1 的列集合
        out = out.drop(columns=_SUBSTEP_COLS)
    if ts is not None:
        out.insert(0, "timestamp", ts.to_numpy())
    extras = {"state_seconds": state_s, "transition_counts": trans, **ev, "forecast_mae_kw": fc_mae}
    return SimulationResult(
        config=cfg, timeseries=out, dt_h=dt,
        segments=pd.DataFrame(seg_rows) if seg_rows else None, extras=extras,
    )
