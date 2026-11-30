"""状态机驱动的风光储荷电力电量平衡测算工具。"""
from .config import SystemConfig, load_config
from .engine import SimulationResult, simulate
from .fsm import (
    INTERFACE_VERSION,
    Directive,
    Observation,
    RuleBasedStateMachine,
    ScheduleStateMachine,
    StateMachine,
    build_state_machine,
)
from .metrics import summarize

__version__ = "0.1.0"
__all__ = [
    "SystemConfig", "load_config", "simulate", "SimulationResult", "summarize",
    "INTERFACE_VERSION", "Directive", "Observation", "StateMachine",
    "RuleBasedStateMachine", "ScheduleStateMachine", "build_state_machine",
]
