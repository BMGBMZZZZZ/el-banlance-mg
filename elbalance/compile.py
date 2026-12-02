"""把调度结果编译成 fsm-mg 场景（事件帧），并汇总电量。

帧的写法取自 fsm-mg examples/ems-day.json：失网 X01 + 接管证据、柴发 U02～U07 反馈、修复 X04、同期合闸 X03。
接管证据和同期许可都是按调度结果自动填的“合成许可”，不代表现场试验结论。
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


def to_scenario(case: dict, segs: list[Segment], acts: list[Action]) -> dict:
    base = case["fsm"]
    cfg = base["config"]
    ess_id = cfg["storage"][0]["id"]
    unit_id = cfg["units"][0]["id"] if cfg.get("units") else None
    pcc = cfg["pccSwitchId"]
    rng = case["policy"]["island"].get("unitRangeMW", [0.0, 0.0])
    st = cfg["storage"][0]
    frames: dict[float, dict] = {}
    unit_on, online_at = False, {}
    by_time: dict[float, list[Action]] = {}
    for a in acts:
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
                    "validFromMin": t, "validUntilMin": t, "demandMW": dict(f["demandMW"]), "acAuxMW": 0, "lossMW": 0,
                    "sources": [{"id": ess_id, "preMW": f["_prevEss"], "minMW": -st["chargeMaxMW"],
                                 "maxMW": st["dischargeMaxMW"]}] + [
                        {"id": r, "preMW": f["_prevPv"][r], "minMW": 0, "maxMW": f["renewableAvailableMW"][r]}
                        for r in f["renewableAvailableMW"]],
                    "checks": {"pathApproved": True, "localReference": True, "qCurrent": True, "response": True,
                               "bridge": True, "steady": True, "takeover": True}}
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
    events = []
    for t in sorted(frames):
        f = frames[t]
        f.pop("_prevEss", None)
        f.pop("_prevPv", None)
        if not f.get("actions", True):
            f.pop("actions")
        events.append({"id": f"EB-{int(round(t * 1000))}", "timeMin": t, **f})
    return {"islandId": base["islandId"], "stepMin": case["horizon"]["stepMin"],
            "endMin": case["horizon"]["hours"] * 60, "init": base["init"], "config": cfg,
            "demandMW": first["demandMW"], "renewableAvailableMW": first["renewableAvailableMW"],
            "supply": first["supply"], "events": events}


def totals(segs: list[Segment]) -> dict:
    z = dict.fromkeys(["demandMWh", "renewableAvailableMWh", "renewableMWh", "curtailedMWh", "gridImportMWh",
                       "gridExportMWh", "storageDischargeMWh", "storageChargeMWh", "dieselMWh", "islandHours",
                       "importLimitExceededHours", "curtailedHours", "islandShortHours"], 0.0)
    for s in segs:
        h = (s.end - s.start) / 60.0
        avail, pv = sum(s.pv_avail.values()), sum(s.pv.values())
        z["demandMWh"] += sum(s.demand.values()) * h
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
        z["curtailedHours"] += h if "CURTAILED" in s.flags else 0.0
        z["islandShortHours"] += h if any(x.startswith("ISLAND_") for x in s.flags) else 0.0
    z["finalEnergyMWh"] = segs[-1].energy_end
    for k in ("importLimitExceededHours", "curtailedHours", "islandShortHours"):
        z[k] = round(z[k], 9)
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
    rows = {k: {"host": a, "fsm": b, "diff": a - b, "ok": abs(a - b) <= tol} for k, (a, b) in pairs.items()}
    done = fsm_result["status"] == "completed" and abs(fsm_result["throughMin"] - report["horizon"]["hours"] * 60) < 1e-6
    return {"completed": done, "status": fsm_result["status"], "throughMin": fsm_result["throughMin"],
            "stop": fsm_result.get("stop"), "physicalENSMWh": f.get("physicalENSMWh"),
            "islandHours": {"host": t["islandHours"], "fsm": fsm_result["modeHours"].get("I", 0.0)},
            "rows": rows, "ok": done and all(r["ok"] for r in rows.values())}
