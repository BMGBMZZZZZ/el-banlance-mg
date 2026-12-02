"""规则式闭环调度：逐段推进储能能量，输出各段的功率分配、负荷组供电状态和设备动作时刻。

模型（与 fsm-mg 账本同式）：储能能量变化率 dE/dt = P_ch·η_ch − P_dis/η_dis（MW，MWh/h），
E 限制在 [E_floor, E_max]；SOC = E / baseMWh。功率符号：储能 acMW 放电为正、充电为负；并网点 gridMW 下网为正。
负荷按 fsm-mg 的负荷组整组切除、整组恢复：stage 1～3 可切，"never" 不切；切除从最低一级开始，恢复从最深一级开始。

起算方式（v0.2）：fsm.init.initialMode 为 G 时从并网起算，可给失网窗口；为 I 时全时段孤网运行（纯离网项目，
或并离网项目的全年孤网评估），参考源须为储能。

并网（G）每段：
  1. 净负荷 = 在供负荷 − 可用新能源 − 柴发；
  2. 储能意愿：充电时段按最大功率充，放电时段只抵下网（不向电网反送）；
  3. 越上网限值时加大充电，越下网限值时加大放电；
  4. 按段长和能量余量截断储能功率，放电下限为 gridReserveSoc（留给失网桥接）；
  5. 仍越上网限值则弃新能源；
  6. 仍越下网限值（v0.2 起默认为硬约束）：先动用备用 SOC，放到放电下限（minMWh；设了 soc.bs 时为 SOC_bs）；
     仍不够则在段首按级整组切负荷（fsm-mg L01，cause=capacity），切到不越限为止。
孤网（I）每段：储能为平衡源。柴发在线时出力 = clamp(净负荷 + 回充功率, min, max)；储能快充满时先降柴发、再弃新能源。
  * 段首储能放电超额定，或已到放电下限仍须放电：在段首按级切负荷；
  * 段内 SOC 从上方降到 soc.shed（门闩已武装、无在线机组、尚有在供可切组）：fsm-mg 按 config.autoShedPermitted
    自动切当前最低一级；宿主按同一能量积分算出该时刻，在此切段并同步切负荷，不另发帧；
  * 段内储能降到放电下限：在该时刻切段、发帧切负荷，使储能不再放电。
复电：在每个主步的起点评估最深一级已切负荷组（fsm-mg 规定先复深级）。按本步余下时间试算，恢复后不再触发切负荷，
  且孤网中恢复后仍须放电时 SOC 不低于 policy.shed.restoreIslandSoc，才发起复电：恢复条件保持 restoreHoldMin 后发第一个 L02
  （fsm-mg 由此启动 restMs 计时，该 L02 记 RESTORE_TIMER_PENDING），再过 restMs 发第二个 L02 提交。复电证据按调度结果自动生成。
柴发启动：孤网中 SOC 降到 soc.start（或入孤网时已低于）由 fsm-mg 自动发启动令，本模块按同一判据算出该时刻，
  再按 startMs、warmMs 排出 U02、U03、U04 的反馈时刻。

适用范围：单岛、单套储能、至多一台柴发、有功平衡；不含无功、网损和优化调度。切负荷只按整组，不做组内部分切除。
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field

EPS_MWH = 1e-6   # 距能量边界留 1 Wh：吸收宿主与 fsm-mg 账本之间逐段累积的浮点差
EPS_MIN = 1e-6
EPS_CUT = 1e-9   # 与 fsm-mg 的 eps 相同：解析边界离自然边界不足此值时并入自然边界
TOL_MW = 1e-9
SOC_TOL = 1e-12  # fsm-mg 按 1e-12 舍入 SOC

LIVE = ("ONLINE", "UNLOADING")   # 机组断路器合位、带载（fsm-mg 的 online）


@dataclass
class Segment:
    start: float
    end: float
    mode: str               # G / I
    demand: dict            # 各负荷组的需求（MW）
    served: dict            # 各负荷组的实际供电（MW），已切除的组为 0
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
    kind: str               # LOSS / RESTORE / RESYNC / U02～U07 / SHED / SOC_SHED / ARM / LOAD_RESTORE
    outage: str | None = None
    ids: list | None = None  # SHED、SOC_SHED、ARM、LOAD_RESTORE：负荷组
    hold: float | None = None  # ARM、LOAD_RESTORE：恢复条件已保持的分钟数（复电证据）


@dataclass
class _State:
    t: float
    e: float
    mode: str
    served: dict                      # 负荷组 → 是否在供
    dg_phase: str = "OFF"
    dg_times: dict = field(default_factory=dict)
    armed: bool = True                # fsm-mg 的 SOC_shed 门闩
    held: tuple | None = None         # 不发帧的续段沿用的 (pv, dg)
    plan: dict | None = None          # 复电计划 {ids, t0, arm, commit}
    shed_step: int | None = None      # 最近一次切负荷所在的主步（fsm-mg 同步内不复电）


def _hour_in(windows: list, hod: float) -> bool:
    return any(a <= hod < b if a <= b else (hod >= a or hod < b) for a, b in windows)


class Dispatcher:
    def __init__(self, case: dict, profile: list[dict]):
        self.case, self.profile = case, profile
        self.step = float(case["horizon"]["stepMin"])
        self.end = float(case["horizon"]["hours"]) * 60.0
        fsm = case["fsm"]
        cfg = fsm["config"]
        st = cfg["storage"]
        if len(st) != 1:
            raise ValueError("本版只支持单套储能")
        self.st = st[0]
        soc = cfg["soc"]
        base = self.st["baseMWh"]
        pol = case["policy"]
        self.pol = pol
        self.base = base
        self.e_max = self.st["maxMWh"]
        self.e_min = self.st["minMWh"]
        self.e_bs = soc["bs"] * base if soc.get("bs") is not None else None
        # fsm-mg 的交流放电下限：设了 SOC_bs 时并网与孤网均为 SOC_bs（本版不处理储备放宽），否则为 minMWh
        self.floor = self.e_bs if self.e_bs is not None else self.e_min
        self.e_reserve = max(self.floor, pol["storage"].get("gridReserveSoc", 0.0) * base)
        self.e_start = soc["start"] * base if soc.get("start") is not None else None
        self.shed_soc = soc["shed"]
        self.e_shed = soc["shed"] * base
        self.delta = soc["delta"]
        self.e_recharge = pol["island"].get("rechargeToSoc", 0.0) * base
        units = cfg.get("units", [])
        if len(units) > 1:
            raise ValueError("本版至多支持一台柴发")
        self.unit = units[0] if units else None
        if self.unit and self.e_bs is not None:
            raise ValueError("本版不支持 soc.bs 与柴发同时配置：到 SOC_bs 时 fsm-mg 由机组接管参考源，宿主未建模")
        self.unit_range = pol["island"].get("unitRangeMW") if self.unit else None
        self.groups = []
        for g in cfg["loads"]:
            if g.get("served") is not True:
                raise ValueError(f"负荷组 {g['id']} 初始须在供（本版不处理初始待复电的组）")
            stage = 0 if g.get("stage") == "never" else int(g["stage"])
            self.groups.append({"id": g["id"], "stage": stage, "hold": float(g.get("restoreHoldMin") or 0.0),
                                "evidence": bool(g.get("restoreHoldMin") or g.get("coldLoadMW") or g.get("restoreNeedsQ")),
                                "needsQ": g.get("restoreNeedsQ") is True})
        self.loads = [g["id"] for g in self.groups]
        self.res = [s["id"] for s in cfg["sources"] if s["kind"] != "ess"]
        self.auto_shed = cfg.get("autoShedPermitted") is True
        self.rest_min = cfg["restMs"] / 60000.0 if cfg.get("restMs") is not None else None
        pcc = pol.get("pcc", {})
        self.cap = pcc.get("maxImportMW")
        self.cap_hard = pcc.get("importLimit", "hard") == "hard"
        self.export_cap = pcc.get("maxExportMW")
        self.use_reserve = pol["storage"].get("reserveAtImportCap", True)
        shed = pol.get("shed", {})
        self.shed_on = shed.get("enabled", True)
        self.restore_e = shed.get("restoreIslandSoc", soc["shed"] + soc["delta"]) * base
        self.restore_margin = float(shed.get("restoreMarginMW", 0.0))
        if self.shed_on and any(g["stage"] for g in self.groups) and self.rest_min is None:
            raise ValueError("有可切负荷组时须给出 config.restMs（fsm-mg 复电计时）")
        init = fsm["init"]
        self.mode0 = init.get("initialMode", "G")
        if self.mode0 not in ("G", "I"):
            raise ValueError("本版只支持从并网（G）或孤网（I）起算")
        if init.get("projectType") == "off_grid" and self.mode0 != "I":
            raise ValueError("纯离网项目须从孤网（I）起算")
        self.outages = sorted(case.get("outages", []), key=lambda o: o["startMin"])
        if self.mode0 == "I":
            if self.outages:
                raise ValueError("孤网起算的算例全时段按孤网运行，不能再给失网窗口")
            ref = cfg.get("reference") or {}
            if ref.get("kind") != "ess" or ref.get("id") != self.st["id"]:
                raise ValueError("孤网起算须以储能为参考源（config.reference）")
        for a, b in zip(self.outages, self.outages[1:]):
            if b["startMin"] < a["endMin"] + pol["island"].get("minGapMin", 120):
                raise ValueError(f"失网窗口 {a['id']} 与 {b['id']} 间隔过短")

    # ---- 曲线与储能 --------------------------------------------------------
    def _row(self, t: float) -> dict:
        return self.profile[min(int(t // self.step), len(self.profile) - 1)]

    def _energy_after(self, e: float, ess: float, minutes: float) -> float:
        rate = -ess / self.st["dischargeEfficiency"] if ess >= 0 else -ess * self.st["chargeEfficiency"]
        return e + rate * minutes / 60.0

    def _at(self, t0: float, e: float, ess: float, level: float) -> float:
        """以放电功率 ess（> 0）从能量 e 降到 level 的时刻（与 fsm-mg 的解析边界同式）。"""
        return t0 + 60.0 * (e - level) * self.st["dischargeEfficiency"] / ess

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

    def _step_of(self, t: float) -> int:
        return int(math.floor((t + EPS_CUT) / self.step))

    def _sheddable(self, s: _State) -> list[dict]:
        return [g for g in self.groups if g["stage"] > 0 and s.served[g["id"]]]

    # ---- 主循环 -----------------------------------------------------------
    def run(self) -> tuple[list[Segment], list[Action]]:
        segs: list[Segment] = []
        acts: list[Action] = []
        s = _State(t=0.0, e=self.st["energyMWh"], mode=self.mode0, served={g: True for g in self.loads})
        outage_iter = iter(self.outages)
        cur = next(outage_iter, None)
        resync_at = None
        while s.t < self.end - EPS_MIN:
            t = s.t
            # 本时刻生效的动作
            if cur and s.mode == "G" and abs(t - cur["startMin"]) < EPS_MIN:
                s.mode, s.armed = "I", True   # 入孤网重新武装 SOC 门闩
                acts.append(Action(t, "LOSS", cur["id"]))
                resync_at = cur["endMin"] + self.pol["island"].get("resyncDelayMin", 0.5)
                acts.append(Action(cur["endMin"], "RESTORE", cur["id"]))
                if self.unit and self.e_start is not None and s.e <= self.e_start and s.dg_phase == "OFF":
                    self._schedule_start(t, s.dg_times)
                    s.dg_phase = "STARTING"
            if s.mode == "I" and resync_at is not None and abs(t - resync_at) < EPS_MIN:
                s.mode = "G"
                acts.append(Action(t, "RESYNC", cur["id"]))
                if s.dg_phase != "OFF":
                    on = s.dg_times["U04"]
                    u05 = max(t + self.pol["island"].get("unloadDelayMin", 5.0), on + self.unit["minOnMs"] / 60000.0)
                    s.dg_times |= {"U05": u05, "U06": u05 + self.pol["island"].get("unloadMin", 1.0)}
                    s.dg_times["U07"] = s.dg_times["U06"] + self.unit["coolMs"] / 60000.0
                cur, resync_at = next(outage_iter, None), None
            for k in ("U02", "U03", "U04", "U05", "U06", "U07"):
                if k in s.dg_times and abs(t - s.dg_times[k]) < EPS_MIN:
                    acts.append(Action(t, k))
                    s.dg_phase = {"U02": "WARMING", "U03": "READY", "U04": "ONLINE", "U05": "UNLOADING",
                                  "U06": "COOLDOWN", "U07": "OFF"}[k]
                    if k == "U07":
                        s.dg_times.clear()
            self._plan_events(s, t, acts)
            if s.mode == "I" and not s.armed and s.e / self.base >= self.shed_soc + self.delta - SOC_TOL:
                s.armed = True        # 回到 soc.shed + delta 以上，门闩复位
            # 下一个自然边界
            nxt = min(self.end, (math.floor(t / self.step + EPS_MIN) + 1) * self.step)
            if cur and s.mode == "G" and cur["startMin"] > t + EPS_MIN:
                nxt = min(nxt, cur["startMin"])
            if s.mode == "I" and resync_at is not None:
                nxt = min(nxt, resync_at)
            for v in s.dg_times.values():
                if v > t + EPS_MIN:
                    nxt = min(nxt, v)
            row = self._row(t)
            demand = {g: float(row[g]) for g in self.loads}
            avail = {r: float(row[r]) for r in self.res}
            nxt = self._plan_edge(s, t, nxt)
            if s.held is None:
                self._frame_sheds(s, t, nxt, demand, avail, acts)   # 与复电试算用同一段长
                if s.plan is None:
                    s.plan = self._plan_restore(s, t, nxt, demand, avail)
                    self._plan_events(s, t, acts)   # 保持时间为 0 时，计时 L02 就在本时刻
                    nxt = self._plan_edge(s, t, nxt)
            seg, cut = self._segment(s, t, nxt, demand, avail)
            self._apply_cut(s, seg, cut, acts)
            segs.append(seg)
            s.e, s.t = seg.energy_end, seg.end
        return segs, sorted(acts, key=lambda a: a.time)

    @staticmethod
    def _plan_edge(s: _State, t: float, nxt: float) -> float:
        if s.plan:
            for k in ("arm", "commit"):
                if s.plan[k] > t + EPS_MIN:
                    nxt = min(nxt, s.plan[k])
        return nxt

    def _plan_events(self, s: _State, t: float, acts: list) -> None:
        """复电计划在本时刻的动作：第一个 L02 启动 restMs 计时（restMs 为 0 时不单发），第二个 L02 提交。"""
        if s.plan and abs(t - s.plan["arm"]) < EPS_MIN and s.plan["arm"] < s.plan["commit"] - EPS_MIN:
            acts.append(Action(t, "ARM", ids=list(s.plan["ids"]), hold=s.plan["arm"] - s.plan["t0"]))
        if s.plan and abs(t - s.plan["commit"]) < EPS_MIN:
            acts.append(Action(t, "LOAD_RESTORE", ids=list(s.plan["ids"]), hold=s.plan["commit"] - s.plan["t0"]))
            for g in s.plan["ids"]:
                s.served[g] = True
            s.plan = None

    # ---- 段首：切负荷 -----------------------------------------------------
    def _frame_sheds(self, s: _State, t: float, nxt: float, demand: dict, avail: dict, acts: list) -> None:
        """发帧时刻：容量不足（并网越下网硬限值、孤网放电超额定或已到放电下限）按级切负荷；
        孤网中门闩已武装且 SOC 已在 soc.shed 处或以下仍须放电时，按 fsm-mg 的瞬时样本自动切一级。"""
        while self.shed_on:
            p = self._powers(s, t, nxt, demand, avail)
            if p["short"] <= TOL_MW:
                break
            cand = self._sheddable(s)
            if not cand:
                break
            stage = min(g["stage"] for g in cand)
            ids = [g["id"] for g in cand if g["stage"] == stage]
            for g in ids:
                s.served[g] = False
            acts.append(Action(t, "SHED", ids=ids))
            s.shed_step = self._step_of(t)
        if s.mode == "I" and s.armed and s.e / self.base <= self.shed_soc + SOC_TOL:
            p = self._powers(s, t, nxt, demand, avail)
            if p["ess"] > TOL_MW:
                s.armed = False
                cand = self._sheddable(s)
                if self.auto_shed and s.dg_phase not in LIVE and cand:
                    stage = min(g["stage"] for g in cand)
                    ids = [g["id"] for g in cand if g["stage"] == stage]
                    for g in ids:
                        s.served[g] = False
                    acts.append(Action(t, "SOC_SHED", ids=ids))
                    s.shed_step = self._step_of(t)

    # ---- 段首：复电计划 ---------------------------------------------------
    def _plan_restore(self, s: _State, t: float, nxt: float, demand: dict, avail: dict) -> dict | None:
        if self.rest_min is None or abs(t - self._step_of(t) * self.step) > EPS_MIN:
            return None
        shed = [g for g in self.groups if g["stage"] > 0 and not s.served[g["id"]]]
        if not shed or s.shed_step == self._step_of(t) or s.dg_phase not in ("OFF", "ONLINE"):
            return None
        top = max(g["stage"] for g in shed)
        rows = [g for g in shed if g["stage"] == top]
        hold = max((g["hold"] for g in rows if g["evidence"]), default=0.0)
        plan = {"ids": [g["id"] for g in rows], "t0": t, "arm": t + hold, "commit": t + hold + self.rest_min}
        if plan["commit"] >= nxt - EPS_MIN:
            return None
        # 试算：本步余下时间按计划推进，不得出现切段事件或容量不足
        d = copy.deepcopy(s)
        d.plan = plan
        edges = sorted({t, plan["arm"], plan["commit"], nxt})
        for a, b in zip(edges, edges[1:]):
            if b - a < EPS_MIN:
                continue
            if abs(a - plan["commit"]) < EPS_MIN:
                for g in plan["ids"]:
                    d.served[g] = True
            p = self._powers(d, a, b, demand, avail)
            margin = self.restore_margin if a >= plan["commit"] - EPS_MIN else 0.0
            if p["short"] > TOL_MW or "IMPORT_CAP_BINDING" in p["flags"] or p["ess"] > self.st["dischargeMaxMW"] - margin + TOL_MW:
                return None
            if d.mode == "G" and self.cap is not None and p["grid"] > self.cap - margin + TOL_MW:
                return None
            if d.mode == "I" and p["ess"] > TOL_MW and a >= plan["commit"] - EPS_MIN and d.e < self.restore_e - 1e-9:
                return None
            seg, cut = self._segment(d, a, b, demand, avail)
            if cut is not None:
                return None
            d.e = seg.energy_end
        return plan

    # ---- 段内功率 ---------------------------------------------------------
    def _powers(self, s: _State, t0: float, t1: float, demand: dict, avail: dict) -> dict:
        served = {g: (demand[g] if s.served[g] else 0.0) for g in self.loads}
        if s.mode == "G":
            return self._grid(t0, t1, served, avail, s.e, s.dg_phase)
        return self._island(t0, t1, served, avail, s.e, s.dg_phase, s.held)

    def _grid(self, t0, t1, served, avail, e, dg_phase) -> dict:
        minutes, flags = t1 - t0, []
        pv = dict(avail)
        hod = (t0 / 60.0) % 24.0
        sp = self.pol["storage"]
        lo = self.unit_range[0] if self.unit_range else 0.0
        dg = lo if dg_phase == "ONLINE" else 0.0
        net_g = sum(served.values()) - sum(pv.values()) - dg
        wish = 0.0
        if _hour_in(sp.get("chargeHours", []), hod):
            wish = -self.st["chargeMaxMW"]
        elif _hour_in(sp.get("dischargeHours", []), hod):
            wish = max(0.0, net_g)
        if self.export_cap is not None and net_g - wish < -self.export_cap:
            wish = net_g + self.export_cap
        if self.cap is not None and net_g - wish > self.cap:
            wish = net_g - self.cap
        ess = self._limit(wish, e, minutes, self.e_reserve)
        grid = net_g - ess
        if self.export_cap is not None and grid < -self.export_cap - TOL_MW:
            self._curtail(pv, -self.export_cap - grid)
            grid = -self.export_cap
            flags.append("CURTAILED")
        short = 0.0
        if self.cap is not None and grid > self.cap + TOL_MW:
            if self.cap_hard:
                flags.append("IMPORT_CAP_BINDING")
                if self.use_reserve:
                    deep = self._limit(net_g - self.cap, e, minutes, self.floor)
                    if deep > ess + TOL_MW:
                        ess = deep
                        grid = net_g - ess
                        flags.append("RESERVE_USED")
                if grid > self.cap + TOL_MW:
                    short = grid - self.cap
            else:
                flags.append("IMPORT_LIMIT_EXCEEDED")
        return {"served": served, "pv": pv, "ess": ess, "dg": dg, "grid": grid, "flags": flags, "short": short}

    def _island(self, t0, t1, served, avail, e, dg_phase, held) -> dict:
        minutes, flags = t1 - t0, []
        lo, hi = self.unit_range if self.unit_range else (0.0, 0.0)
        load = sum(served.values())
        if held is not None:
            pv, dg = dict(held[0]), held[1]
        else:
            pv, dg = dict(avail), 0.0
            if dg_phase == "ONLINE":
                want = load - sum(pv.values()) + (self.st["chargeMaxMW"] if e < self.e_recharge else 0.0)
                dg = max(lo, min(hi, want))
        net = load - sum(pv.values())
        ess = net - dg
        short = 0.0
        if ess < 0:   # 充电：先降柴发，再弃新能源
            allowed = self._limit(ess, e, minutes, self.floor)
            if allowed > ess + 1e-12:
                if held is not None:
                    raise ValueError(f"t={t0:g} min 沿用上一帧出力的续段充电越限，本版未处理（见 _cap_held_charge）")
                if dg_phase == "ONLINE":
                    dg = max(lo, dg - (allowed - ess))
                ess = net - dg
                if allowed > ess + 1e-12:
                    self._curtail(pv, allowed - ess)
                    ess = allowed
                    flags.append("CURTAILED")
        elif ess > TOL_MW:
            if ess > self.st["dischargeMaxMW"] + TOL_MW:
                short = ess - self.st["dischargeMaxMW"]
            elif e - self.floor - EPS_MWH <= 1e-9:
                short = ess     # 已到放电下限，不能再放电
        return {"served": served, "pv": pv, "ess": ess, "dg": dg, "grid": 0.0, "flags": flags, "short": short}

    # ---- 段与段内解析边界 -------------------------------------------------
    def _segment(self, s: _State, t0: float, t1: float, demand: dict, avail: dict) -> tuple[Segment, tuple | None]:
        p = self._powers(s, t0, t1, demand, avail)
        flags = list(p["flags"])
        if p["short"] > TOL_MW:
            flags.append("IMPORT_LIMIT_EXCEEDED" if s.mode == "G" else
                         "ISLAND_POWER_SHORT" if p["ess"] > self.st["dischargeMaxMW"] + TOL_MW else "ISLAND_ENERGY_SHORT")
        cut = None
        if s.mode == "I" and p["ess"] > TOL_MW and p["short"] <= TOL_MW:
            cut = self._cut(s, t0, t1, p["ess"])
            if cut and cut[1] == "SOC_SHED" and s.held is None:
                q = self._cap_held_charge(s, t0, t1, p)
                if q is not p:
                    c2 = self._cut(s, t0, t1, q["ess"])
                    if c2 and c2[1] == "SOC_SHED":
                        p, cut, flags = q, c2, flags + ["CURTAILED"]
        if any(g["stage"] > 0 and not s.served[g["id"]] and demand[g["id"]] > 0 for g in self.groups):
            flags.append("LOAD_SHED")
        end = cut[0] if cut else t1
        seg = Segment(t0, end, s.mode, dict(demand), p["served"], dict(avail), p["pv"], p["ess"], p["dg"], p["grid"],
                      self._energy_after(s.e, p["ess"], end - t0), flags)
        if s.held is not None:
            seg.flags.append("NO_FRAME")    # 该时刻由 fsm-mg 自己按能量积分切段，宿主不另发帧
        return seg, cut

    def _cut(self, s: _State, t0: float, t1: float, ess: float) -> tuple | None:
        """孤网放电段内最早的解析边界：soc.start 下穿（柴发启动）、soc.shed 下穿（自动切一级）、到放电下限。"""
        c = []
        if self.unit and s.dg_phase == "OFF" and self.e_start is not None and s.e > self.e_start:
            c.append((self._at(t0, s.e, ess, self.e_start), 0, "START"))
        if s.armed and s.e > self.e_shed:
            c.append((self._at(t0, s.e, ess, self.e_shed), 1, "SOC_SHED"))
        if s.e - self.floor - EPS_MWH > 1e-9:
            c.append((self._at(t0, s.e, ess, self.floor + EPS_MWH), 2, "FLOOR"))
        c = [x for x in c if t0 + EPS_CUT < x[0] < t1 - EPS_CUT]
        if not c:
            return None
        tc, _, kind = min(c)
        return (tc, kind)

    def _cap_held_charge(self, s: _State, t0: float, t1: float, p: dict) -> dict:
        """段内将由 fsm-mg 自动切一级：续段沿用本帧的光伏与柴发出力。若切后储能转为充电且超过额定，
        本帧预先弃光，使续段的充电功率不越限；续段会把储能充满的情形本版不处理（直接报错）。"""
        cand = self._sheddable(s)
        if not (self.auto_shed and s.dg_phase not in LIVE and cand):
            return p
        stage = min(g["stage"] for g in cand)
        ids = {g["id"] for g in cand if g["stage"] == stage}
        after = sum(v for g, v in p["served"].items() if g not in ids)
        top = after - p["dg"] + self.st["chargeMaxMW"]
        q = p
        if sum(p["pv"].values()) > top + TOL_MW:
            pv = dict(p["pv"])
            self._curtail(pv, sum(pv.values()) - top)
            ess = sum(p["served"].values()) - sum(pv.values()) - p["dg"]
            if ess > self.st["dischargeMaxMW"] + TOL_MW:
                raise ValueError(f"t={t0:g} min 为限制自动切负荷后的充电功率而弃光，段首放电随之超额定，本版未处理")
            q = {**p, "pv": pv, "ess": ess}
        tc = self._at(t0, s.e, q["ess"], self.e_shed)
        charge = max(0.0, sum(q["pv"].values()) + q["dg"] - after)
        if self.e_shed + charge * self.st["chargeEfficiency"] * (t1 - tc) / 60.0 > self.e_max - EPS_MWH:
            raise ValueError(f"t={t0:g} min 自动切负荷后的续段会把储能充满，本版未处理")
        return q

    def _apply_cut(self, s: _State, seg: Segment, cut: tuple | None, acts: list) -> None:
        """段末：自然边界之后发帧；soc.start、soc.shed 下穿之后由 fsm-mg 自己切段，续段沿用本帧出力、不发帧；
        到放电下限之后发帧切负荷。"""
        if cut is None:
            s.held = None
            return
        tc, kind = cut
        if kind == "START":
            self._schedule_start(tc, s.dg_times)
            s.dg_phase = "STARTING"
            seg.flags.append("SOC_START_SPLIT")
            s.held = (dict(seg.pv), seg.dg)
        elif kind == "SOC_SHED":
            s.armed = False
            cand = self._sheddable(s)
            if self.auto_shed and s.dg_phase not in LIVE and cand:
                stage = min(g["stage"] for g in cand)
                ids = [g["id"] for g in cand if g["stage"] == stage]
                for g in ids:
                    s.served[g] = False
                acts.append(Action(tc, "SOC_SHED", ids=ids))
                s.shed_step = self._step_of(tc)
            elif cand and s.dg_phase not in LIVE:
                seg.flags.append("SOC_SHED_EDGE_UNACTED")
            s.held = (dict(seg.pv), seg.dg)
        else:   # FLOOR：在该时刻发帧切负荷
            s.held = None

    def _schedule_start(self, t: float, dg_times: dict) -> None:
        grid = self.pol["island"].get("feedbackGridMin", 0.5)
        up = lambda x: math.ceil(x / grid - EPS_MIN) * grid  # noqa: E731
        u02 = up(t + self.unit["startMs"] / 60000.0)
        u03 = up(u02 + self.unit["warmMs"] / 60000.0)
        dg_times |= {"U02": u02, "U03": u03, "U04": u03 + self.pol["island"].get("closeDelayMin", 0.5)}

    @staticmethod
    def _curtail(pv: dict, amount: float) -> None:
        total = sum(pv.values())
        if total <= 0:
            return
        k = max(0.0, 1.0 - amount / total)
        for r in pv:
            pv[r] *= k
