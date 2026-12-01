"""系统参数模型与 YAML 配置读取。

单位约定：功率 kW（交流母线侧），电量 kWh，时间 h，SOC 为标幺值（基准 = 额定能量 e_rated_kwh）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import yaml


@dataclass
class LoadTier:
    """负荷分级。priority 数值越小越重要；功率缺额时从 priority 最大的一级开始切除。"""

    name: str
    priority: int
    share: float  # 占总负荷的比例，各级之和须为 1


@dataclass
class BessConfig:
    e_rated_kwh: float = 0.0
    p_charge_max_kw: float = 0.0  # 交流侧最大充电功率
    p_discharge_max_kw: float = 0.0  # 交流侧最大放电功率
    eta_charge: float = 0.95  # 交流→电芯 单程效率（含 PCS、变压器）
    eta_discharge: float = 0.95  # 电芯→交流 单程效率
    soc_min: float = 0.1
    soc_max: float = 0.9
    soc_init: float = 0.5
    self_discharge_per_h: float = 0.0  # 每小时自放电率（对当前能量）

    def validate(self) -> None:
        if not (0 <= self.soc_min <= self.soc_init <= self.soc_max <= 1):
            raise ValueError("BESS 须满足 0 <= soc_min <= soc_init <= soc_max <= 1")
        if not (0 < self.eta_charge <= 1 and 0 < self.eta_discharge <= 1):
            raise ValueError("BESS 效率须在 (0, 1]")


@dataclass
class GridConfig:
    connected: bool = True  # False = 纯离网系统
    import_limit_kw: float = float("inf")  # 下网功率上限（变压器容量/需量/批复容量）
    export_limit_kw: float = 0.0  # 上网功率上限；0 = 并网不上网（防逆流）


@dataclass
class GensetConfig:
    """可调度备用电源（柴发/燃机）。只做电量级建模，不含启动时间与爬坡。"""

    p_max_kw: float = 0.0
    p_min_kw: float = 0.0  # 最小技术出力（低于此值不允许长期运行）


@dataclass
class ItConfig:
    """IT 负荷（仅 load.model = it_cooling）。it_kw 定义在 UPS 输入侧（母线侧），已含 UPS 与配电损耗。"""

    peak_kw: float = 0.0  # it_pu 的基准
    priority: int = 0  # 切除优先级，须小于 cooling.priority
    heat_pu: float = 1.0  # 每 kW IT 电功率的发热量 [kWth/kWe]；1.0 即能量守恒


@dataclass
class TesConfig:
    """热缓冲：蓄冷罐，可合并计入允许温升对应的热惯性预算。单位为冷量 kWth / kWhth。"""

    e_rated_kwhth: float = 0.0  # 可用冷量；0 = 无
    q_charge_max_kwth: float = float("inf")
    q_discharge_max_kwth: float = float("inf")
    soc_init: float = 1.0  # 假设应急蓄冷罐平时保持满
    loss_per_h: float = 0.0  # 静态损失率（对当前蓄冷量）


@dataclass
class CoolingConfig:
    priority: int = 1
    # 制冷系统单位冷量电耗曲线 [[环境温度 °C, kWe/kWth], ...]，分段线性、区间外取端点值；必填
    kwe_per_kwth: list = field(default_factory=list)
    aux_kwe_per_kwth: float = 0.0  # 蓄冷放冷无法替代的部分（末端风机、水泵）
    tes: TesConfig = field(default_factory=TesConfig)


@dataclass
class UpsConfig:
    """UPS 电池：母线上的无损小储能，仅为所带分级的缺额做桥接。初始为满。"""

    tiers: list | None = None  # 所带负荷分级；it_cooling 模式默认 [it]
    e_kwh: float = 0.0  # 负荷侧可用电量；0 = 无 UPS
    recharge_kw: float | None = None  # 从母线回充的最大功率；e_kwh > 0 时必填（项目数据，不给默认值）


@dataclass
class ForecastConfig:
    horizon_h: float = 0.0  # 前瞻时长；0 = 关闭
    source: str = "perfect"  # perfect | persistence | columns
    persistence_lag_h: float = 24.0  # 0 = 保持当前值
    grid: str = "none"  # none | perfect | columns
    signals: list = field(default_factory=list)  # 需要前瞻的 signals 列名


@dataclass
class SystemConfig:
    name: str = "case"
    dt_h: float | None = None  # 步长；None 时由时间戳推断
    pv_capacity_kw: float = 0.0
    wind_capacity_kw: float = 0.0
    load_peak_kw: float = 0.0  # 仅当时序给 load_pu 时使用
    tiers: list[LoadTier] = field(default_factory=lambda: [LoadTier("all", 1, 1.0)])
    bess: BessConfig = field(default_factory=BessConfig)
    grid: GridConfig = field(default_factory=GridConfig)
    genset: GensetConfig = field(default_factory=GensetConfig)
    reserve_requirement_pu: float = 0.0  # 上备用需求，基准 = 当步实供负荷
    load_model: str = "aggregate"  # aggregate | it_cooling
    it: ItConfig = field(default_factory=ItConfig)
    cooling: CoolingConfig = field(default_factory=CoolingConfig)
    ups: UpsConfig = field(default_factory=UpsConfig)
    forecast: ForecastConfig = field(default_factory=ForecastConfig)
    timeseries_path: str | None = None
    state_machine: dict[str, Any] = field(default_factory=lambda: {"type": "rule_based"})

    def validate(self) -> None:
        self.bess.validate()
        if abs(sum(t.share for t in self.tiers) - 1.0) > 1e-6:
            raise ValueError("负荷分级 share 之和须为 1")
        if len({t.name for t in self.tiers}) != len(self.tiers):
            raise ValueError("负荷分级名称不能重复")
        if self.genset.p_min_kw > self.genset.p_max_kw:
            raise ValueError("genset.p_min_kw 不能大于 p_max_kw")
        if self.load_model not in ("aggregate", "it_cooling"):
            raise ValueError(f"load.model 须为 aggregate 或 it_cooling，得到 {self.load_model!r}")
        if self.load_model == "it_cooling":
            c = self.cooling
            try:
                curve = np.asarray(c.kwe_per_kwth, dtype=float)
            except (TypeError, ValueError):
                curve = np.empty(0)
            if curve.ndim != 2 or curve.shape[1] != 2 or len(curve) < 1 or not np.isfinite(curve).all():
                raise ValueError("it_cooling 模式必须给出 load.cooling.kwe_per_kwth 曲线：[[°C, kWe/kWth], ...]，数值有限")
            if (np.diff(curve[:, 0]) <= 0).any():
                raise ValueError("load.cooling.kwe_per_kwth 的温度须严格递增")
            if c.aux_kwe_per_kwth < 0 or (curve[:, 1] < c.aux_kwe_per_kwth).any():
                raise ValueError("load.cooling.kwe_per_kwth 各点须不小于 aux_kwe_per_kwth，且均非负")
            if not self.it.heat_pu > 0:
                raise ValueError("load.it.heat_pu 须大于 0")
            if c.tes.loss_per_h < 0:
                raise ValueError("load.cooling.tes.loss_per_h 须非负")
            if not c.priority > self.it.priority:
                raise ValueError("load.cooling.priority 须大于 load.it.priority（先切制冷后切 IT）")
            if not 0 <= c.tes.soc_init <= 1:
                raise ValueError("load.cooling.tes.soc_init 须在 0–1")
            if min(c.tes.e_rated_kwhth, c.tes.q_charge_max_kwth, c.tes.q_discharge_max_kwth) < 0:
                raise ValueError("load.cooling.tes 的容量与速率须非负")
        u = self.ups
        if u.e_kwh < 0:
            raise ValueError("load.ups.e_kwh 须非负")
        if u.e_kwh > 0:
            if not math.isfinite(u.e_kwh) or (u.recharge_kw is not None and not math.isfinite(u.recharge_kw)):
                raise ValueError("load.ups 的 e_kwh 与 recharge_kw 须为有限值")
            if self.load_model == "it_cooling" and "cooling" in (u.tiers or []) and "it" not in u.tiers:
                # 否则会出现 IT 已失电而 UPS 仍给制冷供电，机组为不存在的热量运行
                raise ValueError("load.ups.tiers 含 cooling 时必须同时含 it")
            if u.recharge_kw is None or u.recharge_kw < 0:
                raise ValueError("load.ups.e_kwh > 0 时必须给出非负的 load.ups.recharge_kw")
            if not u.tiers or set(u.tiers) - {t.name for t in self.tiers}:
                raise ValueError("load.ups.tiers 缺失或含未定义的负荷分级")
        f = self.forecast
        if f.source not in ("perfect", "persistence", "columns"):
            raise ValueError(f"forecast.source 须为 perfect/persistence/columns，得到 {f.source!r}")
        if f.grid not in ("none", "perfect", "columns"):
            raise ValueError(f"forecast.grid 须为 none/perfect/columns，得到 {f.grid!r}")
        if not (0 <= f.horizon_h < math.inf and 0 <= f.persistence_lag_h < math.inf):
            raise ValueError("forecast.horizon_h 与 persistence_lag_h 须为有限非负数")


def _known(cls, data: dict[str, Any], where: str) -> dict[str, Any]:
    """校验字段名，并把数值字段统一转为 float（PyYAML 会把 4e3 这类写法读成字符串）；拒绝 NaN。"""
    flds = cls.__dataclass_fields__
    unknown = set(data) - set(flds)
    if unknown:
        raise ValueError(f"配置 {where} 含未知字段: {sorted(unknown)}")
    out = dict(data)
    for key, value in data.items():
        if "float" not in str(flds[key].type) or value is None:
            continue
        try:
            num = float(value)
        except (TypeError, ValueError):
            num = math.nan
        if isinstance(value, bool) or math.isnan(num):
            raise ValueError(f"配置 {where}.{key} 须为数值，得到 {value!r}")
        out[key] = num
    return out


def _section(raw: dict[str, Any], key: str, allowed: set[str]) -> dict[str, Any]:
    data = raw.pop(key, None) or {}
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"配置 {key} 含未知字段: {sorted(unknown)}")
    return data


def config_from_dict(raw: dict[str, Any], base_dir: Path | None = None) -> SystemConfig:
    raw = dict(raw)
    cfg = SystemConfig(name=raw.pop("name", "case"))
    cfg.dt_h = _section(raw, "time", {"dt_h"}).get("dt_h")
    cfg.pv_capacity_kw = float(_section(raw, "pv", {"capacity_kw"}).get("capacity_kw", 0.0))
    cfg.wind_capacity_kw = float(_section(raw, "wind", {"capacity_kw"}).get("capacity_kw", 0.0))
    load = raw.pop("load", None) or {}
    unknown = set(load) - {"peak_kw", "tiers", "model", "it", "cooling", "ups"}
    if unknown:
        raise ValueError(f"配置 load 含未知字段: {sorted(unknown)}")
    cfg.load_peak_kw = float(load.get("peak_kw", 0.0))
    if load.get("tiers"):
        cfg.tiers = [LoadTier(**_known(LoadTier, t, "load.tiers")) for t in load["tiers"]]
    cfg.load_model = load.get("model", "aggregate")
    cfg.it = ItConfig(**_known(ItConfig, load.get("it") or {}, "load.it"))
    cool = dict(load.get("cooling") or {})
    tes = TesConfig(**_known(TesConfig, cool.pop("tes", None) or {}, "load.cooling.tes"))
    cfg.cooling = CoolingConfig(**_known(CoolingConfig, cool, "load.cooling"), tes=tes)
    cfg.ups = UpsConfig(**_known(UpsConfig, load.get("ups") or {}, "load.ups"))
    if cfg.load_model == "it_cooling":
        if {t.name for t in cfg.tiers} & {"it", "cooling"}:
            raise ValueError("it_cooling 模式下 it / cooling 为保留分级名，不能出现在 load.tiers")
        # IT 与制冷作为 share=0 的保留分级接入现有切负荷机制；其需求由引擎逐步计算
        cfg.tiers = cfg.tiers + [
            LoadTier("cooling", cfg.cooling.priority, 0.0), LoadTier("it", cfg.it.priority, 0.0)]
        if cfg.ups.tiers is None:
            cfg.ups.tiers = ["it"]
    cfg.forecast = ForecastConfig(**_known(ForecastConfig, raw.pop("forecast", None) or {}, "forecast"))
    cfg.bess = BessConfig(**_known(BessConfig, raw.pop("bess", None) or {}, "bess"))
    cfg.grid = GridConfig(**_known(GridConfig, raw.pop("grid", None) or {}, "grid"))
    cfg.genset = GensetConfig(**_known(GensetConfig, raw.pop("genset", None) or {}, "genset"))
    cfg.reserve_requirement_pu = float(_section(raw, "reserve", {"requirement_pu"}).get("requirement_pu", 0.0))
    ts = _section(raw, "timeseries", {"path"}).get("path")
    if ts:
        p = Path(ts)
        cfg.timeseries_path = str(p if p.is_absolute() or base_dir is None else base_dir / p)
    cfg.state_machine = _section(
        raw, "state_machine", {"type", "params", "entry_point", "state_map", "transitions", "max_segments"},
    ) or {"type": "rule_based"}
    if raw:
        raise ValueError(f"配置含未知顶层字段: {sorted(raw)}")
    cfg.validate()
    return cfg


def load_config(path: str | Path) -> SystemConfig:
    path = Path(path)
    with open(path, encoding="utf-8") as f:
        return config_from_dict(yaml.safe_load(f), base_dir=path.parent)
