"""把调度结果编译成 fsm-mg 场景（事件帧），并汇总电量。

帧的写法取自 fsm-mg examples/ems-day.json：失网 X01 + 接管证据、柴发 U02～U07 反馈、修复 X04、同期合闸 X03；
v0.2 增加切负荷 L01（cause=capacity）和复电 L02（先启动 restMs 计时、再提交）；v0.3 保一二级负荷备用的切负荷
同样是 L01（cause=capacity），token 前缀为 SHED-RESERVE。fsm-mg 在 soc.shed 下穿时自动切的一级
（SOC_SHED）不发帧。接管证据、同期许可和复电证据都是按调度结果自动填的“合成许可”，不代表现场试验结论。
"""

from __future__ import annotations

from .dispatch import Action, Segment

UNIT_TOKENS = {"U02": "DG-START", "U03": "DG-WARM", "U04": "DG-ONLINE", "U05": "DG-UNLOAD",
               "U06": "DG-OFFLINE", "U07": "DG-STOP"}


def _supply(seg: Segment, ess_id: str, unit_id: str | None, unit_on: bool) -> dict:
    s = {"balanceBy": "grid" if seg.mode == "G" else ess_id, "renewableMW": dict(seg.pv)}
    if seg.mode == "G":
        s["storageMW"] = {ess_id: seg.ess}
    if unit_id is not None:
        s["unitMW"] = {unit_id: seg.dg} if unit_on else {}
    return s


def _restore_evidence(cfg: dict, a: Action) -> dict:
    rows = [g for g in cfg["loads"] if g["id"] in a.ids]
    if not any(g.get("restoreHoldMin") or g.get("coldLoadMW") or g.get("restoreNeedsQ") for g in rows):
        return {}
    ev = {"confirmed": True, "holdMin": a.hold, "source": "el-banlance-mg 合成复电证据（按调度结果自动生成）"}
    if any(g.get("restoreNeedsQ") is True for g in rows):
        ev["qCurrent"] = True
    return {"restoreEvidence": ev}


def to_scenario(case: dict, segs: list[Segment], acts: list[Action]) -> dict:
    base = case["fsm"]
    cfg = base["config"]
    ess_id = cfg["storage"][0]["id"]
    unit_id = cfg["units"][0]["id"] if cfg.get("units") else None
    pcc = cfg.get("pccSwitchId")   # 纯离网项目没有并网点（不会出现失网、再并网动作）
    rng = case["policy"]["island"].get("unitRangeMW", [0.0, 0.0])
    st = cfg["storage"][0]
    frames: dict[float, dict] = {}
    unit_on, online_at = False, {}
    by_time: dict[float, list[Action]] = {}
    for a in acts:
        if a.kind != "SOC_SHED":   # fsm-mg 在 soc.shed 下穿时自己切，不发帧
            by_time.setdefault(a.time, []).append(a)
    # 柴发在线区间：U04 到 U06
    on_spans, t_on = [], None
    for a in acts:
        if a.kind == "U04":
            t_on = a.time
        elif a.kind == "U06" and t_on is not None:
            on_spans.append((t_on, a.time))
            t_on = None
    if t_on is not None:
        on_spans.append((t_on, float("inf")))
    is_on = lambda t: any(a - 1e-9 <= t < b - 1e-9 for a, b in on_spans)  # noqa: E731

    prev = None
    for seg in segs:
        if "NO_FRAME" in seg.flags:
            prev = seg
            continue
        f = {"demandMW": dict(seg.demand), "renewableAvailableMW": dict(seg.pv_avail),
             "supply": _supply(seg, ess_id, unit_id, is_on(seg.start))}
        frames[seg.start] = f
        f["_servedMW"] = dict(seg.served)
        f["_prevEss"] = prev.ess if prev else 0.0
        f["_prevPv"] = dict(prev.pv) if prev else dict(seg.pv)
        prev = seg
    n = 0
    for t, group in sorted(by_time.items()):
        f = frames.setdefault(t, {})
        actions = f.setdefault("actions", [])
        for a in group:
            if a.kind == "LOSS":
                n += 1
                reason = f"GRID_LOSS_{a.outage}"
                actions.append({"rule": "X01", "id": pcc, "token": f"PCC-OPEN-{a.outage}", "reason": reason,
                                "closed": False, "actual": True})
                f["facts"] = {"gridLost": True}
                f["reference"] = {"kind": "ess", "id": ess_id}
                f["transferEvidence"] = {
                    "timeMin": t, "source": "el-banlance-mg 合成接管证据（按调度结果自动生成）",
                    "validFromMin": t, "validUntilMin": t, "demandMW": dict(f["_servedMW"]), "acAuxMW": 0, "lossMW": 0,
                    "sources": [{"id": ess_id, "preMW": f["_prevEss"], "minMW": -st["chargeMaxMW"],
                                 "maxMW": st["dischargeMaxMW"]}] + [
                        {"id": r, "preMW": f["_prevPv"][r], "minMW": 0, "maxMW": f["renewableAvailableMW"][r]}
                        for r in f["renewableAvailableMW"]],
                    "checks": {"pathApproved": True, "localReference": True, "qCurrent": True, "response": True,
                               "bridge": True, "steady": True, "takeover": True}}
            elif a.kind == "SHED":   # 容量不足和保一二级负荷备用（v0.3）都按 capacity 切；token 区分两者，便于追溯
                tag = "SHED-RESERVE" if a.reason == "reserve" else "SHED"
                actions.append({"rule": "L01", "cause": "capacity", "ids": list(a.ids), "approved": True, "actual": True,
                                "token": f"{tag}-{'-'.join(a.ids)}-{int(round(t * 1000))}"})
            elif a.kind in ("ARM", "LOAD_RESTORE"):
                tag = "ARM" if a.kind == "ARM" else "RESTORE"
                actions.append({"rule": "L02", "ids": list(a.ids), "approved": True, "actual": True,
                                "token": f"LOAD-{tag}-{'-'.join(a.ids)}-{int(round(t * 1000))}", **_restore_evidence(cfg, a)})
            elif a.kind == "RESTORE":
                actions.append({"rule": "X04", "id": pcc, "token": f"PCC-REPAIR-{a.outage}",
                                "reason": f"GRID_LOSS_{a.outage}", "actual": True})
            elif a.kind == "RESYNC":
                actions.append({"rule": "X03", "id": pcc, "token": f"PCC-CLOSE-{a.outage}", "closed": True,
                                "actual": True, "approved": True,
                                "resyncPermits": {"path": True, "operation": True, "grounding": True, "sync": True}})
                f["facts"] = {"resyncComplete": True}
                f["reference"] = {"kind": "grid", "id": pcc}
            else:
                actions.append({"rule": a.kind, "id": unit_id, "token": f"{UNIT_TOKENS[a.kind]}-{int(round(t * 1000))}",
                                "approved": True, "actual": True})
                if a.kind == "U04":
                    f["unitRanges"] = {unit_id: {"minMW": rng[0], "maxMW": rng[1]}}
                elif a.kind == "U05":
                    f["unitRanges"] = {unit_id: {"minMW": 0, "maxMW": rng[0]}}
    first = frames.pop(0.0)
    for k in ("_servedMW", "_prevEss", "_prevPv"):
        first.pop(k, None)
    events = []
    if first.get("actions"):   # 零时刻的动作（如孤网起算即容量不足）须放在 t=0 的事件帧里
        events.append({"id": "EB-0", "timeMin": 0.0, "actions": first.pop("actions"), "supply": first["supply"]})
    for t in sorted(frames):
        f = frames[t]
        for k in ("_servedMW", "_prevEss", "_prevPv"):
            f.pop(k, None)
        if not f.get("actions", True):
            f.pop("actions")
        events.append({"id": f"EB-{int(round(t * 1000))}", "timeMin": t, **f})
    return {"islandId": base["islandId"], "stepMin": case["horizon"]["stepMin"],
            "endMin": case["horizon"]["hours"] * 60, "init": base["init"], "config": cfg,
            "demandMW": first["demandMW"], "renewableAvailableMW": first["renewableAvailableMW"],
            "supply": first["supply"], "events": events}


def totals(segs: list[Segment], base_mwh: float | None = None) -> dict:
    z = dict.fromkeys(["demandMWh", "servedMWh", "shedMWh", "renewableAvailableMWh", "renewableMWh", "curtailedMWh",
                       "gridImportMWh", "gridExportMWh", "storageDischargeMWh", "storageChargeMWh", "dieselMWh",
                       "islandHours", "importLimitExceededHours", "importCapBindingHours", "reserveUsedHours",
                       "shedHours", "curtailedHours", "islandShortHours"], 0.0)
    groups: dict[str, dict] = {}
    e_min = None
    for s in segs:
        h = (s.end - s.start) / 60.0
        avail, pv = sum(s.pv_avail.values()), sum(s.pv.values())
        demand, served = sum(s.demand.values()), sum(s.served.values())
        z["demandMWh"] += demand * h
        z["servedMWh"] += served * h
        z["shedMWh"] += (demand - served) * h
        for g, d in s.demand.items():
            row = groups.setdefault(g, {"demandMWh": 0.0, "servedMWh": 0.0})
            row["demandMWh"] += d * h
            row["servedMWh"] += s.served[g] * h
        z["renewableAvailableMWh"] += avail * h
        z["renewableMWh"] += pv * h
        z["curtailedMWh"] += (avail - pv) * h
        z["gridImportMWh"] += max(s.grid, 0.0) * h
        z["gridExportMWh"] += max(-s.grid, 0.0) * h
        z["storageDischargeMWh"] += max(s.ess, 0.0) * h
        z["storageChargeMWh"] += max(-s.ess, 0.0) * h
        z["dieselMWh"] += s.dg * h
        z["islandHours"] += h if s.mode == "I" else 0.0
        z["importLimitExceededHours"] += h if "IMPORT_LIMIT_EXCEEDED" in s.flags else 0.0
        z["importCapBindingHours"] += h if "IMPORT_CAP_BINDING" in s.flags else 0.0
        z["reserveUsedHours"] += h if "RESERVE_USED" in s.flags else 0.0
        z["shedHours"] += h if "LOAD_SHED" in s.flags else 0.0
        z["curtailedHours"] += h if "CURTAILED" in s.flags else 0.0
        z["islandShortHours"] += h if any(x.startswith("ISLAND_") for x in s.flags) else 0.0
        e_min = s.energy_end if e_min is None else min(e_min, s.energy_end)
    z["finalEnergyMWh"] = segs[-1].energy_end
    z["minEnergyMWh"] = e_min
    if base_mwh:
        z["minSoc"] = e_min / base_mwh
    z["servedPct"] = 100.0 * z["servedMWh"] / z["demandMWh"] if z["demandMWh"] > 0 else None
    for k in ("importLimitExceededHours", "importCapBindingHours", "reserveUsedHours", "shedHours", "curtailedHours",
              "islandShortHours"):
        z[k] = round(z[k], 9)
    z["loads"] = groups
    return z


def verify(report: dict, fsm_result: dict, tol: float = 1e-6) -> dict:
    """调度汇总与 fsm-mg 账本逐项比较（MWh）。"""
    t, f = report["totals"], fsm_result["totals"]
    pairs = {
        "demandMWh": (t["demandMWh"], f["demandMWh"]),
        "renewableMWh": (t["renewableMWh"], f["pvMWh"] + f.get("windMWh", 0) + f.get("hydroMWh", 0)),
        "gridNetMWh": (t["gridImportMWh"] - t["gridExportMWh"], f["gridMWh"]),
        "storageDischargeMWh": (t["storageDischargeMWh"], f["storageDischargeMWh"]),
        "storageChargeMWh": (t["storageChargeMWh"], f["storageChargeMWh"]),
        "dieselMWh": (t["dieselMWh"], f["dieselMWh"]),
        "finalEnergyMWh": (t["finalEnergyMWh"], sum(fsm_result["energyMWh"].values())),
    }
    if "servedMWh" in t:   # v0.2：切负荷后的实际供电与物理缺供
        pairs["servedMWh"] = (t["servedMWh"], f["servedMWh"])
        pairs["physicalENSMWh"] = (t["shedMWh"], f["physicalENSMWh"])
        for g, row in (t.get("loads") or {}).items():
            pairs[f"servedMWh[{g}]"] = (row["servedMWh"], fsm_result["loadTotals"][g]["servedMWh"])
    rows = {k: {"host": a, "fsm": b, "diff": a - b, "ok": abs(a - b) <= tol} for k, (a, b) in pairs.items()}
    done = fsm_result["status"] == "completed" and abs(fsm_result["throughMin"] - report["horizon"]["hours"] * 60) < 1e-6
    # 复电时第一个 L02 只启动 restMs 计时，fsm-mg 记 RESTORE_TIMER_PENDING：这是协议的一部分，不算异常
    expected = [x for x in fsm_result.get("findings", []) if x.get("code") == "RESTORE_TIMER_PENDING"
                and str(x.get("token", x.get("detail", ""))).startswith("LOAD-ARM-")]
    other = [x for x in fsm_result.get("findings", []) if x not in expected]
    return {"completed": done, "status": fsm_result["status"], "throughMin": fsm_result["throughMin"],
            "stop": fsm_result.get("stop"), "physicalENSMWh": f.get("physicalENSMWh"),
            "findings": {"restoreArming": len(expected), "other": [{k: x.get(k) for k in ("code", "timeMin")} for x in other]},
            "islandHours": {"host": t["islandHours"], "fsm": fsm_result["modeHours"].get("I", 0.0)},
            "rows": rows, "ok": done and all(r["ok"] for r in rows.values())}
