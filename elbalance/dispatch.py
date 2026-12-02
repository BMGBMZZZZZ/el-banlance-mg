"""规则式闭环调度：逐段推进储能能量，输出各段的功率分配和设备动作时刻。

模型（与 fsm-mg 账本同式）：储能能量变化率 dE/dt = P_ch·η_ch − P_dis/η_dis（MW，MWh/h），
E 限制在 [E_floor, E_max]；SOC = E / baseMWh。功率符号：储能 acMW 放电为正、充电为负；并网点 gridMW 下网为正。

并网（G）每段：
  1. 净负荷 net = 负荷 − 可用新能源；
  2. 储能意愿：充电时段按最大功率充，放电时段只抵下网（不向电网反送）；
  3. 越上网限值时加大充电，越下网限值时加大放电；
  4. 按段长和能量余量截断储能功率（步内能量截断）；
  5. 仍越上网限值则弃新能源；仍越下网限值只记录，不处置。
孤网（I）每段：储能为平衡源。柴发在线时出力 = clamp(净负荷 + 回充功率, min, max)，
储能充满前先降柴发、再弃新能源；储能放电超过额定或放空则记为不可行（本版不做减载）。
柴发启动：孤网中 SOC 降到 soc.start（或入孤网时已低于）由 fsm-mg 自动发启动令，
本模块按同一判据算出该时刻，再按 startMs、warmMs 排出 U02、U03、U04 的反馈时刻。

适用范围：单岛、单套储能、至多一台柴发、有功平衡；不含无功、网损、减载和优化调度。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

EPS_MWH = 1e-9   # 距能量边界留的余量，避免浮点误差越界
EPS_MIN = 1e-6


@dataclass
class Segment:
    start: float
    end: float
    mode: str               # G / I
    demand: dict
    pv_avail: dict
    pv: dict
    ess: float
    dg: float
    grid: float
    energy_end: float
    flags: list = field(default_factory=list)


@dataclass
class Action:
    time: float
    kind: str               # LOSS / RESTORE / RESYNC / U02 / U03 / U04 / U05 / U06 / U07
    outage: str | None = None


def _hour_in(windows: list, hod: float) -> bool:
    return any(a <= hod < b if a <= b else (hod >= a or hod < b) for a, b in windows)


class Dispatcher:
    def __init__(self, case: dict, profile: list[dict]):
        self.case, self.profile = case, profile
        self.step = float(case["horizon"]["stepMin"])
        self.end = float(case["horizon"]["hours"]) * 60.0
        st = case["fsm"]["config"]["storage"]
        if len(st) != 1:
            raise ValueError("本版只支持单套储能")
        self.st = st[0]
        soc = case["fsm"]["config"]["soc"]
        base = self.st["baseMWh"]
        pol = case["policy"]
        self.pol = pol
        self.e_max = self.st["maxMWh"]
        self.e_min = self.st["minMWh"]
        self.e_reserve = max(self.e_min, pol["storage"].get("gridReserveSoc", 0.0) * base)
        self.e_start = soc["start"] * base if soc.get("start") is not None else None
        self.e_recharge = pol["island"].get("rechargeToSoc", 0.0) * base
        units = case["fsm"]["config"].get("units", [])
        if len(units) > 1:
            raise ValueError("本版至多支持一台柴发")
        self.unit = units[0] if units else None
        self.unit_range = pol["island"].get("unitRangeMW") if self.unit else None
        self.loads = [g["id"] for g in case["fsm"]["config"]["loads"]]
        self.res = [s["id"] for s in case["fsm"]["config"]["sources"] if s["kind"] != "ess"]
        self.outages = sorted(case.get("outages", []), key=lambda o: o["startMin"])
        for a, b in zip(self.outages, self.outages[1:]):
            if b["startMin"] < a["endMin"] + pol["island"].get("minGapMin", 120):
                raise ValueError(f"失网窗口 {a['id']} 与 {b['id']} 间隔过短")

    # ---- 曲线 -------------------------------------------------------------
    def _row(self, t: float) -> dict:
        return self.profile[min(int(t // self.step), len(self.profile) - 1)]

    def _energy_after(self, e: float, ess: float, minutes: float) -> float:
        rate = -ess / self.st["dischargeEfficiency"] if ess >= 0 else -ess * self.st["chargeEfficiency"]
        return e + rate * minutes / 60.0

    def _limit(self, ess: float, e: float, minutes: float, floor: float) -> float:
        """按段长和能量余量截断储能功率。"""
        h = minutes / 60.0
        ess = max(-self.st["chargeMaxMW"], min(self.st["dischargeMaxMW"], ess))
        if ess < 0:
            room = max(0.0, self.e_max - e - EPS_MWH)
            ess = -min(-ess, room / (self.st["chargeEfficiency"] * h))
        elif ess > 0:
            room = max(0.0, e - floor - EPS_MWH)
            ess = min(ess, room * self.st["dischargeEfficiency"] / h)
        return ess

    # ---- 主循环 -----------------------------------------------------------
    def run(self) -> tuple[list[Segment], list[Action]]:
        segs: list[Segment] = []
        acts: list[Action] = []
        e = self.st["energyMWh"]
        mode, dg_phase, t = "G", "OFF", 0.0
        dg_times: dict[str, float] = {}      # 已排定的柴发动作时刻
        outage_iter = iter(self.outages)
        cur = next(outage_iter, None)
        resync_at = None
        while t < self.end - EPS_MIN:
            # 本时刻生效的动作
            if cur and mode == "G" and abs(t - cur["startMin"]) < EPS_MIN:
                mode = "I"
                acts.append(Action(t, "LOSS", cur["id"]))
                resync_at = cur["endMin"] + self.pol["island"].get("resyncDelayMin", 0.5)
                acts.append(Action(cur["endMin"], "RESTORE", cur["id"]))
                if self.unit and self.e_start is not None and e <= self.e_start and dg_phase == "OFF":
                    self._schedule_start(t, dg_times)
                    dg_phase = "STARTING"
            if mode == "I" and resync_at is not None and abs(t - resync_at) < EPS_MIN:
                mode = "G"
                acts.append(Action(t, "RESYNC", cur["id"]))
                if dg_phase != "OFF":
                    on = dg_times["U04"]
                    u05 = max(t + self.pol["island"].get("unloadDelayMin", 5.0), on + self.unit["minOnMs"] / 60000.0)
                    dg_times |= {"U05": u05, "U06": u05 + self.pol["island"].get("unloadMin", 1.0)}
                    dg_times["U07"] = dg_times["U06"] + self.unit["coolMs"] / 60000.0
                cur, resync_at = next(outage_iter, None), None
            for k in ("U02", "U03", "U04", "U05", "U06", "U07"):
                if k in dg_times and abs(t - dg_times[k]) < EPS_MIN:
                    acts.append(Action(t, k))
                    dg_phase = {"U02": "WARMING", "U03": "READY", "U04": "ONLINE", "U05": "UNLOADING",
                                "U06": "COOLDOWN", "U07": "OFF"}[k]
                    if k == "U07":
                        dg_times.clear()
            # 下一个断点
            nxt = min(self.end, (math.floor(t / self.step + EPS_MIN) + 1) * self.step)
            if cur and mode == "G" and cur["startMin"] > t + EPS_MIN:
                nxt = min(nxt, cur["startMin"])
            if mode == "I":
                nxt = min(nxt, resync_at)
            for v in dg_times.values():
                if v > t + EPS_MIN:
                    nxt = min(nxt, v)
            row = self._row(t)
            demand = {g: float(row[g]) for g in self.loads}
            avail = {r: float(row[r]) for r in self.res}
            seg, cross = self._segment(t, nxt, mode, dg_phase, demand, avail, e)
            if cross is not None and dg_phase == "OFF" and self.unit:
                # 段内 SOC 降到 soc.start：fsm-mg 在该时刻自动发启动令，在此切段并排定反馈
                seg, _ = self._segment(t, cross, mode, dg_phase, demand, avail, e)
                self._schedule_start(cross, dg_times)
                dg_phase = "STARTING"
            if segs and "SOC_START_SPLIT" in segs[-1].flags and segs[-1].end == seg.start:
                seg.flags.append("NO_FRAME")   # 该时刻由 fsm-mg 自己按能量积分切段，宿主不另发帧
            if cross is not None and dg_phase == "STARTING" and seg.end == cross:
                seg.flags.append("SOC_START_SPLIT")
            segs.append(seg)
            e, t = seg.energy_end, seg.end
        return segs, sorted(acts, key=lambda a: a.time)

    def _schedule_start(self, t: float, dg_times: dict) -> None:
        grid = self.pol["island"].get("feedbackGridMin", 0.5)
        up = lambda x: math.ceil(x / grid - EPS_MIN) * grid  # noqa: E731
        u02 = up(t + self.unit["startMs"] / 60000.0)
        u03 = up(u02 + self.unit["warmMs"] / 60000.0)
        dg_times |= {"U02": u02, "U03": u03, "U04": u03 + self.pol["island"].get("closeDelayMin", 0.5)}

    def _segment(self, t0, t1, mode, dg_phase, demand, avail, e):
        minutes, flags = t1 - t0, []
        load, pv = sum(demand.values()), dict(avail)
        net = load - sum(pv.values())
        hod = (t0 / 60.0) % 24.0
        sp, pcc = self.pol["storage"], self.pol.get("pcc", {})
        dg, cross = 0.0, None
        lo, hi = self.unit_range if self.unit_range else (0.0, 0.0)
        if mode == "G":
            if dg_phase == "ONLINE":
                dg = lo
            elif dg_phase == "UNLOADING":
                dg = 0.0
            net_g = net - dg
            wish = 0.0
            if _hour_in(sp.get("chargeHours", []), hod):
                wish = -self.st["chargeMaxMW"]
            elif _hour_in(sp.get("dischargeHours", []), hod):
                wish = max(0.0, net_g)
            if "maxExportMW" in pcc and net_g - wish < -pcc["maxExportMW"]:
                wish = net_g + pcc["maxExportMW"]
            if "maxImportMW" in pcc and net_g - wish > pcc["maxImportMW"]:
                wish = net_g - pcc["maxImportMW"]
            ess = self._limit(wish, e, minutes, self.e_reserve)
            grid = net_g - ess
            if "maxExportMW" in pcc and grid < -pcc["maxExportMW"] - 1e-9:
                self._curtail(pv, -pcc["maxExportMW"] - grid)
                grid = -pcc["maxExportMW"]
                flags.append("CURTAILED")
            if "maxImportMW" in pcc and grid > pcc["maxImportMW"] + 1e-9:
                flags.append("IMPORT_LIMIT_EXCEEDED")
        else:
            grid = 0.0
            if dg_phase == "ONLINE":
                want = net + (self.st["chargeMaxMW"] if e < self.e_recharge else 0.0)
                dg = max(lo, min(hi, want))
            ess = net - dg
            if ess < 0:  # 充电：先降柴发，再弃新能源
                allowed = self._limit(ess, e, minutes, self.e_min)
                if allowed > ess + 1e-12:
                    if dg_phase == "ONLINE":
                        dg = max(lo, dg - (allowed - ess))
                    ess = net - dg
                    if allowed > ess + 1e-12:
                        self._curtail(pv, allowed - ess)
                        ess = allowed
                        flags.append("CURTAILED")
            else:
                if ess > self.st["dischargeMaxMW"] + 1e-9:
                    flags.append("ISLAND_POWER_SHORT")
                if self._energy_after(e, ess, minutes) < self.e_min - EPS_MWH:
                    flags.append("ISLAND_ENERGY_SHORT")
                if self.e_start is not None and dg_phase == "OFF" and e > self.e_start and ess > 0:
                    to_start = (e - self.e_start) * self.st["dischargeEfficiency"] / ess * 60.0
                    if to_start < minutes - EPS_MIN:
                        cross = t0 + to_start
        return Segment(t0, t1, mode, demand, avail, pv, ess, dg, grid, self._energy_after(e, ess, minutes), flags), cross

    @staticmethod
    def _curtail(pv: dict, amount: float) -> None:
        total = sum(pv.values())
        if total <= 0:
            return
        k = max(0.0, 1.0 - amount / total)
        for r in pv:
            pv[r] *= k
