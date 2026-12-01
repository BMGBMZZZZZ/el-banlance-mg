"""外部状态机桩（v0.2 接口）：返回步内分段列表，并自己维护跨步定时器。

演示内容：电网失电 → 母线切换 → 柴发启动 → 冷机重启 → 稳定孤岛；复电后回到并网。
不依赖 elbalance；所有时长均为示意值。定时器按"剩余秒数"保存，序列长于一步时自动顺延到下一步。
"""

DEAD_BUS = {"grid_connected": False, "bess_mode": "idle", "genset_enabled": False, "re_enabled": False}
SEQUENCE = (  # (状态名, 时长参数名, 指令字段)
    ("TRANSFER", "transfer_s", DEAD_BUS),                                   # 母线失压
    ("GENSET_START", "genset_start_s", {"grid_connected": False}),          # 储能构网带载，柴发未并入
    ("CHILLER_RESTART", "chiller_restart_s",                                # 柴发已并入，冷机重启中
     {"grid_connected": False, "genset_enabled": True, "shed_tiers": ["cooling"]}),
)
ISLAND = {"state": "ISLAND", "grid_connected": False, "genset_enabled": True}
EPS_S = 1e-6  # 浮点残差按 0 处理，避免给下一步留下极短的分段


class SegmentStateMachine:
    def __init__(self, transfer_s=10, genset_start_s=60, chiller_restart_s=300, reserve_soc=0.3):
        self.durations = {"transfer_s": transfer_s, "genset_start_s": genset_start_s,
                          "chiller_restart_s": chiller_restart_s}
        self.reserve_soc = reserve_soc
        self.reset(None)

    def reset(self, config):   # 每次仿真开始前由引擎调用
        self.pending = []      # 尚未走完的过渡段 [(状态名, 剩余秒数, 指令字段)]
        self.islanded = False

    def step(self, obs):
        o = obs.as_dict()      # 只用纯数据
        if o["grid_available"]:
            self.islanded, self.pending = False, []
            # 预测窗口里净负荷为正的步数多于一半时，把储能充到备电保留值以上
            fc = o["forecast"]
            net = [l - p - w for l, p, w in zip(fc.get("load_demand_kw", []), fc.get("pv_avail_kw", []),
                                                fc.get("wind_avail_kw", []))]
            if o["soc"] < self.reserve_soc or (net and sum(x > 0 for x in net) > len(net) / 2 and o["soc"] < 0.6):
                return {"state": "GRID_CHARGE", "soc_min": self.reserve_soc, "bess_mode": "setpoint",
                        "bess_setpoint_kw": -1e9, "allow_grid_charge": True}
            return {"state": "GRID", "soc_min": self.reserve_soc}
        if not self.islanded:  # 本步初失电：装入过渡序列
            self.islanded = True
            self.pending = [(name, float(self.durations[key]), fields) for name, key, fields in SEQUENCE]
        left = o["dt_h"] * 3600.0
        segments = []
        while self.pending and left > EPS_S:
            name, remain, fields = self.pending[0]
            use = min(remain, left)
            segments.append({"state": name, "duration_s": use, **fields})
            left -= use
            if remain - use > EPS_S:
                self.pending[0] = (name, remain - use, fields)
            else:
                self.pending.pop(0)
        if left > EPS_S:
            segments.append(dict(ISLAND))       # 最后一段不带 duration_s，占满剩余时间
        else:
            segments[-1].pop("duration_s")
        return segments
