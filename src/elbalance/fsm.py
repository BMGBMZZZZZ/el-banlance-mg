"""状态机接口层（预留给外部状态机仓库）。

协议（逐步闭环）：
    每个时间步，引擎构造 Observation（本步量测 + 上一步结果）→ 状态机 step() →
    返回 Directive（状态名 + 策略参数）→ 引擎按 Directive 做本步功率平衡。

外部状态机接入不需要依赖本包：step() 可以返回
    - Directive 实例；
    - dict（字段同 Directive，至少含 "state"）；
    - str（仅状态名），此时由配置里的 state_map 把状态名映射为策略参数。
观测量可用 Observation.as_dict() 转为纯 dict 传给外部实现。
"""
from __future__ import annotations

import importlib
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Mapping, Protocol, runtime_checkable

from .config import SystemConfig

INTERFACE_VERSION = "0.1"

BESS_MODES = ("auto", "idle", "setpoint")


@dataclass
class Observation:
    """引擎 → 状态机。功率 kW，均为本步开始时可知的量。"""

    step: int
    timestamp: Any  # pandas.Timestamp 或 None
    dt_h: float
    pv_avail_kw: float
    wind_avail_kw: float
    load_demand_kw: float
    soc: float
    grid_available: bool  # 外部电网是否可用（时序 grid_available 列 且 grid.connected）
    prev_state: str | None
    prev: Mapping[str, float]  # 上一步结果行（首步为空 dict），键同输出时序列名
    signals: Mapping[str, float]  # 时序 CSV 中的其余列（电价、调度限电指令等），原样透传

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Directive:
    """状态机 → 引擎。None 表示沿用系统配置的默认值。"""

    state: str
    grid_connected: bool = True  # False = 主动离网（PCC 断开）；电网不可用时引擎强制离网
    import_limit_kw: float | None = None  # 只能在配置限值以内收紧
    export_limit_kw: float | None = None
    bess_mode: str = "auto"  # auto: 跟随净负荷；idle: 闭锁；setpoint: 按给定功率
    bess_setpoint_kw: float = 0.0  # 仅 setpoint 模式；正 = 放电，负 = 充电
    allow_grid_charge: bool = False  # setpoint 充电时是否允许从电网取电
    soc_min: float | None = None  # 运行 SOC 下限（如并网时保留备电容量），只能在硬限值内收紧
    soc_max: float | None = None
    genset_enabled: bool = False
    shed_tiers: tuple[str, ...] = ()  # 主动切除的负荷分级名称
    params: dict[str, Any] = field(default_factory=dict)  # 预留扩展，引擎不解释

    def __post_init__(self) -> None:
        if self.bess_mode not in BESS_MODES:
            raise ValueError(f"bess_mode 须为 {BESS_MODES}，得到 {self.bess_mode!r}")
        self.shed_tiers = tuple(self.shed_tiers)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "Directive":
        names = {f.name for f in fields(cls)}
        unknown = set(data) - names
        if unknown:
            raise ValueError(f"Directive 含未知字段: {sorted(unknown)}")
        return cls(**data)


@runtime_checkable
class StateMachine(Protocol):
    def reset(self, config: SystemConfig) -> None:
        """仿真开始前调用一次。"""

    def step(self, obs: Observation) -> Directive | Mapping[str, Any] | str:
        """每个时间步调用一次，返回本步指令。"""


class RuleBasedStateMachine:
    """占位用的规则状态机，外部状态机就绪后替换。

    状态：
        GRID_NORMAL    并网：储能跟随净负荷，SOC 不低于 reserve_soc（备电保留）；
                       SOC 低于 reserve_soc 时以 reserve_charge_kw 补电（可从电网取电）。
        ISLAND_NORMAL  离网：储能跟随净负荷，备用电源允许投入。
        ISLAND_LOW_SOC 离网且 SOC 低：主动切除 priority >= shed_priority 的负荷。
                       进入/退出带滞环（low_soc_enter / low_soc_exit）。
    """

    def __init__(
        self,
        reserve_soc: float | None = None,
        reserve_charge_kw: float | None = None,
        low_soc_enter: float = 0.2,
        low_soc_exit: float = 0.4,
        shed_priority: int = 3,
        genset_in_island: bool = True,
    ) -> None:
        if low_soc_exit < low_soc_enter:
            raise ValueError("low_soc_exit 须不小于 low_soc_enter")
        self.reserve_soc = reserve_soc
        self.reserve_charge_kw = reserve_charge_kw
        self.low_soc_enter = low_soc_enter
        self.low_soc_exit = low_soc_exit
        self.shed_priority = shed_priority
        self.genset_in_island = genset_in_island

    def reset(self, config: SystemConfig) -> None:
        self._state = "GRID_NORMAL" if config.grid.connected else "ISLAND_NORMAL"
        self._reserve = config.bess.soc_min if self.reserve_soc is None else self.reserve_soc
        self._charge_kw = (
            config.bess.p_charge_max_kw if self.reserve_charge_kw is None else self.reserve_charge_kw
        )
        self._shed = tuple(t.name for t in config.tiers if t.priority >= self.shed_priority)

    def step(self, obs: Observation) -> Directive:
        if obs.grid_available:
            self._state = "GRID_NORMAL"
        elif self._state == "GRID_NORMAL":
            self._state = "ISLAND_NORMAL"
        if self._state == "ISLAND_NORMAL" and obs.soc <= self.low_soc_enter:
            self._state = "ISLAND_LOW_SOC"
        elif self._state == "ISLAND_LOW_SOC" and obs.soc >= self.low_soc_exit:
            self._state = "ISLAND_NORMAL"

        if self._state == "GRID_NORMAL":
            if obs.soc < self._reserve - 1e-9:
                return Directive(
                    state=self._state, soc_min=self._reserve, bess_mode="setpoint",
                    bess_setpoint_kw=-self._charge_kw, allow_grid_charge=True,
                )
            return Directive(state=self._state, soc_min=self._reserve)
        return Directive(
            state=self._state,
            grid_connected=False,
            genset_enabled=self.genset_in_island,
            shed_tiers=self._shed if self._state == "ISLAND_LOW_SOC" else (),
        )


class ScheduleStateMachine:
    """按时间表切换（事件/场景序列语义）。

    events: [{start, end, state, ...Directive 字段}]，start/end 为步序号（含 start，不含 end）；
    多个事件重叠时后者优先。default: 时间表之外使用的 Directive 字段。
    """

    def __init__(self, events: list[dict[str, Any]], default: dict[str, Any] | None = None) -> None:
        self._default = Directive.from_mapping({"state": "DEFAULT", **(default or {})})
        self._events = []
        for ev in events:
            ev = dict(ev)
            start, end = int(ev.pop("start")), int(ev.pop("end"))
            self._events.append((start, end, Directive.from_mapping(ev)))

    def reset(self, config: SystemConfig) -> None:
        pass

    def step(self, obs: Observation) -> Directive:
        out = self._default
        for start, end, d in self._events:
            if start <= obs.step < end:
                out = d
        return out


class _Adapter:
    """把任意外部实现的返回值规范化为 Directive。"""

    def __init__(self, inner: Any, state_map: Mapping[str, Mapping[str, Any]] | None) -> None:
        if not callable(getattr(inner, "step", None)):
            raise TypeError("状态机对象须实现 step(obs)")
        self.inner = inner
        self.state_map = {k: dict(v or {}) for k, v in (state_map or {}).items()}

    def reset(self, config: SystemConfig) -> None:
        if callable(getattr(self.inner, "reset", None)):
            self.inner.reset(config)

    def step(self, obs: Observation) -> Directive:
        out = self.inner.step(obs)
        if isinstance(out, Directive):
            return out
        if isinstance(out, str):
            if out not in self.state_map:
                raise KeyError(f"状态 {out!r} 未在 state_machine.state_map 中定义")
            return Directive.from_mapping({"state": out, **self.state_map[out]})
        if isinstance(out, Mapping):
            base = self.state_map.get(out.get("state"), {})
            return Directive.from_mapping({**base, **out})
        raise TypeError(f"状态机 step() 返回了不支持的类型: {type(out).__name__}")


def build_state_machine(spec: Mapping[str, Any] | StateMachine | None) -> StateMachine:
    """由配置构造状态机。

    spec:
        type: rule_based | schedule | external
        params: {...}                  传给构造函数
        entry_point: "pkg.module:attr" 仅 external；attr 为类或工厂函数，以 **params 调用
        state_map: {STATE: {Directive 字段}}  状态名 → 策略参数的映射（可选）
    """
    if spec is None:
        spec = {"type": "rule_based"}
    if not isinstance(spec, Mapping):
        return _Adapter(spec, None)
    kind = spec.get("type", "rule_based")
    params = dict(spec.get("params") or {})
    if kind == "rule_based":
        inner: Any = RuleBasedStateMachine(**params)
    elif kind == "schedule":
        inner = ScheduleStateMachine(**params)
    elif kind == "external":
        module, _, attr = str(spec.get("entry_point", "")).partition(":")
        if not module or not attr:
            raise ValueError('external 状态机需要 entry_point: "pkg.module:attr"')
        inner = getattr(importlib.import_module(module), attr)(**params)
    else:
        raise ValueError(f"未知状态机类型: {kind!r}")
    return _Adapter(inner, spec.get("state_map"))
