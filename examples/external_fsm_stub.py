"""外部状态机桩：演示最小接入形态——不依赖 elbalance，step() 只返回状态名。"""


class StubStateMachine:
    def __init__(self, low_soc: float = 0.25):
        self.low_soc = low_soc

    def reset(self, config):  # 可选
        pass

    def step(self, obs):
        if obs.grid_available:
            return "GRID"
        return "ISLAND_ECO" if obs.soc < self.low_soc else "ISLAND"
