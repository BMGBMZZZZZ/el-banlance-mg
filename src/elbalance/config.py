"""系统参数模型与 YAML 配置读取。

单位约定：功率 kW（交流母线侧），电量 kWh，时间 h，SOC 为标幺值（基准 = 额定能量 e_rated_kwh）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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


def _known(cls, data: dict[str, Any], where: str) -> dict[str, Any]:
    unknown = set(data) - set(cls.__dataclass_fields__)
    if unknown:
        raise ValueError(f"配置 {where} 含未知字段: {sorted(unknown)}")
    return data


def config_from_dict(raw: dict[str, Any], base_dir: Path | None = None) -> SystemConfig:
    raw = dict(raw)
    cfg = SystemConfig(name=raw.pop("name", "case"))
    cfg.dt_h = (raw.pop("time", None) or {}).get("dt_h")
    cfg.pv_capacity_kw = float((raw.pop("pv", None) or {}).get("capacity_kw", 0.0))
    cfg.wind_capacity_kw = float((raw.pop("wind", None) or {}).get("capacity_kw", 0.0))
    load = raw.pop("load", None) or {}
    cfg.load_peak_kw = float(load.get("peak_kw", 0.0))
    if load.get("tiers"):
        cfg.tiers = [LoadTier(**_known(LoadTier, t, "load.tiers")) for t in load["tiers"]]
    cfg.bess = BessConfig(**_known(BessConfig, raw.pop("bess", None) or {}, "bess"))
    cfg.grid = GridConfig(**_known(GridConfig, raw.pop("grid", None) or {}, "grid"))
    cfg.genset = GensetConfig(**_known(GensetConfig, raw.pop("genset", None) or {}, "genset"))
    cfg.reserve_requirement_pu = float((raw.pop("reserve", None) or {}).get("requirement_pu", 0.0))
    ts = (raw.pop("timeseries", None) or {}).get("path")
    if ts:
        p = Path(ts)
        cfg.timeseries_path = str(p if p.is_absolute() or base_dir is None else base_dir / p)
    cfg.state_machine = raw.pop("state_machine", None) or {"type": "rule_based"}
    if raw:
        raise ValueError(f"配置含未知顶层字段: {sorted(raw)}")
    cfg.validate()
    return cfg


def load_config(path: str | Path) -> SystemConfig:
    path = Path(path)
    with open(path, encoding="utf-8") as f:
        return config_from_dict(yaml.safe_load(f), base_dir=path.parent)
