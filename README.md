# el-banlance-mg

> 版本 v0.3。**本次更新**：孤网一二级负荷备用（`policy.shed.reserve`）和步内复电（`policy.shed.restoreWithinStep`），标【v0.3】。两项都是可选字段，不设时与 v0.2 逐位相同。
>
> v0.2：孤网起算、购电上限改为硬约束、动用备用 SOC、分级切负荷与复电（标【v0.2】）。示例数据全部是合成的（`dataClass: synthetic`），只用于打通流程，**不能用于工程结论**。

**结论**：本仓库是微电网电力电量平衡的闭环调度宿主（dispatch host）。它把逐时源荷曲线、失网窗口和调度规则编译成 [fsm-mg](https://github.com/BMGBMZZZZZ/fsm-mg) 可以回放的场景，并保证储能能量不越界。【v0.2】容量不足时不再只记标志：并网时购电上限是硬约束，先动用备用 SOC，再按 fsm-mg 的负荷级别整组切负荷；孤网可从第 0 分钟起算，按 SOC_shed 和放电下限分级切负荷，条件恢复后按级复电。三个 8760 h 合成算例（基准年、压力场景、全年孤网）经 fsm-mg 回放全程完成，各项电量与 fsm-mg 账本的差不超过 1.3e-10 MWh。【v0.3】孤网可给一二级负荷留 x 小时的储能电量：放电到备用点时先切三级负荷，SOC 回到备用点加回差以上才复电；复电可在主步内任一时刻开始，但 fsm-mg 每个主步只允许一次普通复电，所以仍是每步至多一级。

为什么需要它：fsm-mg 只回放事件，不做调度。储能功率、柴发出力、切负荷与复电都要由外部逐时给定；开环给定时，回放会在储能充满或放空处停算。

## 输入与输出

| | 文件 | 内容 |
|---|---|---|
| 输入 | `case.json`（[dispatch-case.v1](contracts/dispatch-case.v1.schema.json)） | 时长与步长、曲线文件、fsm-mg 的设备配置、调度规则、失网窗口 |
| 输入 | `profiles.csv` | 每行一个步长；列名是负荷组和新能源电源的 id；单位 MW |
| 输出 | `scenario.json` | fsm-mg 场景：每段一帧功率分配，外加失网、柴发启停、再并网、【v0.2】切负荷（L01）与复电（L02）的动作帧 |
| 输出 | `dispatch.segments.csv` | 逐段功率与段末储能能量；【v0.2】增加在供负荷 `servedMW` 和已切负荷组 `shedGroups` |
| 输出 | `dispatch.report.json` | 电量汇总、动作时刻、越限与弃电小时数；【v0.2】增加实际供电、缺供电量、备用 SOC 动用小时、切负荷小时、最低 SOC 和分组电量；【v0.3】`derived`（备用的功率、能量、SOC 和复电门槛），切负荷动作带 `reason`（`capacity` / `reserve`） |

符号约定：储能放电为正、充电为负；并网点下网为正；功率 MW，能量 MWh，时间为起点后的分钟。

## 运行

需要 Python ≥ 3.10（无第三方依赖）；回放需要 Node ≥ 22 和 fsm-mg 检出。

```bash
python -m elbalance compile examples/year-synth/case.json --out out/year-synth
```

```bash
node ../fsm-mg/bin/fsm-mg.cjs out/year-synth/scenario.json --output out/year-synth/fsm.result.json
```

```bash
python -m elbalance verify out/year-synth/dispatch.report.json out/year-synth/fsm.result.json
```

第三条命令逐项比较调度汇总与 fsm-mg 账本，全部一致时退出码为 0，否则为 3。【v0.2】比较项增加实际供电、物理缺供和分组供电；输出里的 `findings.restoreArming` 是复电计时的 L02 条数（见下文），`findings.other` 是其余 fsm-mg 告警。fsm-mg 不覆盖已有的结果文件，重跑前先删除或换文件名。

测试：

```bash
python -m pytest -q
```

## 调度规则

规则式、确定性，不是优化调度。

| 方式 | 规则 |
|---|---|
| 起算【v0.2】 | `fsm.init.initialMode` 为 `G` 时从并网起算，可给失网窗口；为 `I` 时全时段孤网（纯离网项目，或并离网项目的全年孤网评估），参考源须为储能，不能给失网窗口。【v0.3】纯离网项目（`projectType: "off_grid"`）可以不给 `pccSwitchId`、不设并网点开关；fsm-mg 要求这类项目设黑启动预留 `soc.bs`（放电下限 < SOC_bs < soc.shed），宿主的放电下限随之取 SOC_bs |
| 并网 | 1. 充电时段按最大功率充；放电时段只抵下网，不向电网反送。2. 越上网限值时加大充电，越下网限值时加大放电。3. 按段长和能量余量截断储能功率，放电下限取 `gridReserveSoc`，留给失网桥接。4. 仍越上网限值则弃新能源 |
| 购电上限【v0.2】 | 默认硬约束（`policy.pcc.importLimit: "hard"`）。仍越下网限值时：先动用备用 SOC，放到 `minMWh`（设了 `soc.bs` 时到 SOC_bs，与 fsm-mg 的并网态预留一致）；仍不够则在段首按级切负荷，切到不越限为止。`"soft"` 为 v0.1 行为，只记 `IMPORT_LIMIT_EXCEEDED` |
| 孤网 | 储能作平衡源。柴发在线时出力 = clamp(净负荷 + 回充功率, min, max)。储能快充满时先降柴发，再弃新能源 |
| 孤网切负荷【v0.2】 | ① 段首储能放电超额定，或已到放电下限仍须放电：在段首按级切负荷。② 段内 SOC 从上方降到 `soc.shed`（门闩已武装、无在线机组、尚有在供可切组）：fsm-mg 按 `config.autoShedPermitted` 自动切当前最低一级；宿主用同一能量积分算出该时刻，在此切段并同步切负荷，不另发帧。③ 段内储能降到放电下限：在该时刻发帧切负荷，使储能不再放电 |
| 复电【v0.2】 | 每个主步起点评估最深一级已切负荷组（fsm-mg 规定先复深级）。按本步余下时间试算：恢复后不再触发切负荷、不需动用备用 SOC，孤网中恢复后仍须放电时 SOC 不低于 `policy.shed.restoreIslandSoc`（默认 `soc.shed + soc.delta`），才发起复电。恢复条件保持 `restoreHoldMin` 后发第一个 L02，fsm-mg 由此启动 `restMs` 计时（该条记 `RESTORE_TIMER_PENDING`）；再过 `restMs` 发第二个 L02 提交。每步至多复一级，切过负荷的主步内不复电 |
| 一二级负荷备用【v0.3】 | `policy.shed.reserve = {protect, hours, basis}`。E_res = E_level + hours × P / η_dis：P 取全时段保护组需求之和的峰值（`basis: "peak"`，含压力场景系数，缺省）或给定值（`"loadMW"`）；`"forecast"` 时 hours × P 换成未来 hours 小时保护组需求的积分（完全预测，备用点随时间变化，在一个主步内线性，hours 须为主步长的整数倍），是乐观边界；E_level 是保护组最后被切的能量点，`autoShedPermitted` 时为 `soc.shed`（fsm-mg 在此自动切当前最低一级，此时只剩保护组），否则为放电下限。孤网放电时 SOC 降到 E_res：在该时刻切段、发帧，按级切非保护组（L01，cause=capacity，token 前缀 `SHED-RESERVE`），直到储能不再放电；非保护组复电要求提交时 SOC ≥ E_res + `hysteresisSoc`（默认 `soc.delta`），不论提交后充电还是放电。只在孤网生效；不计光伏和柴发对保护组的支撑。非保护组的级别须都低于保护组（fsm-mg 从最低在供级切起） |
| 步内复电【v0.3】 | `policy.shed.restoreWithinStep: true`：复电计划可从任一帧起算，不必等整点；孤网充电段内 SOC 升到下一级的复电门槛时在该时刻切段、发帧。约束不变：fsm-mg 每个主步至多提交一次普通复电（规则表 L02“每主步最多一个普通阶段”），切过负荷的主步不复电，计划（保持 + `restMs`）须在本步内完成。所以 3 级负荷全部恢复仍至少要 3 个主步；要在 1 h 内逐级恢复，须把主步改小（例如 `stepMin` 15 min，场景帧数和全年潮流段数约增至 4 倍） |
| 柴发启停 | SOC 降到 `soc.start`（或入孤网时已低于）时 fsm-mg 自动发启动令；宿主按同一判据算出该时刻，再按 `startMs`、`warmMs` 排出启动、暖机、并机反馈。再并网后满足最小运行时间再卸载、分闸、冷却 |
| 压力场景 | `profiles.modifiers` 在指定时段把指定列乘以系数（例如连续阴雨把光伏乘 0.15），与失网窗口叠加 |

储能能量按与 fsm-mg 账本相同的公式推进：dE/dt = P_ch·η_ch − P_dis/η_dis。【v0.2】宿主距能量边界留 1 Wh（`EPS_MWH = 1e-6` MWh），吸收宿主与 fsm-mg 账本之间逐段累积的浮点差；v0.1 为 1e-9 MWh，示例电量因此在第四位小数上有差别。

【v0.2】切负荷只按整组：fsm-mg 的 L01 一次切掉当前最低一级的全部组，不能只切一组里的一部分。缺额小而可切组大时，实际切掉的电量会明显多于缺额（见“适用范围与限制”）。

## 验算

| 项目 | 手算 | 程序 |
|---|---|---|
| 充电截断：E = 0.6 MWh，E_max = 1.0，η_ch = 0.95，1 h | (1.0 − 0.6) / (0.95 × 1) = 0.4211 MW，小于额定 0.45 MW | `tests/test_dispatch.py::test_hand_check_charge_truncation` |
| 并网放电下限：E = 0.8，预留 0.6，η_dis = 0.95，1 h | (0.8 − 0.6) × 0.95 = 0.19 MW | 同上 |
| 孤网到柴发启动阈值：净负荷 1.248065 MW，E 从 1.0 降到 0.5 | 0.5 × 0.95 / 1.248065 × 60 = 22.835 min | `test_hand_check_soc_start_crossing` |
| 【v0.2】购电硬约束：上限 5 MW，负荷 7 MW，E = 4 MWh，预留 3 MWh，下限 1 MWh，η = 1 | 第 0 h 动用备用放 2 MW（E 4 → 2），下网 5 MW；第 1 h 备用只剩 1 MWh，切一级 X（2 MW）；第 2 h 光伏 4 MW，120 min 计时、125 min 复电；缺供 2 × (1 + 5/60) = 2.1667 MWh | `tests/test_v02.py::test_hard_import_cap_uses_the_reserve_then_sheds_and_restores` |
| 【v0.2】孤网起算：E0 = 3 MWh，soc.shed = 0.2，负荷 4 MW，η = 1 | 15 min 时 SOC 到 0.2，fsm-mg 自动切 X；F 2 MW 再放 30 min 到下限，45 min 切 F；fsm-mg 自己算出的切 X 时刻与宿主一致 | `test_island_start_sheds_at_soc_shed_and_at_the_floor_then_restores` |
| 【v0.2】复电保持与 SOC 门槛 | X 的保持时间 10 min：130 min 计时、135 min 提交，复电证据 holdMin = 15；SOC 低于 `restoreIslandSoc` 时不复电 | `test_restore_waits_for_hold_time_and_soc` |

| 【v0.3】一二级负荷备用与步内复电：E0 = 6 MWh，soc.shed = 0.2，F 受保护 1 h（峰值 2 MW），η = 1 | E_res = 2 + 1 × 2 = 4 MWh（SOC 0.4），门槛 4.1 MWh。0～30 min 放 4 MW 到 E_res，30 min 切 X；F 再放 60 min 到 soc.shed，90 min fsm-mg 自动切 F；第 2 h 光伏 2.5 MW，125 min 复 F；第 3 h 光伏 6 MW，E 在 180 + 60 × (4.1 − 2.6667)/4 = 201.5 min 到门槛，201.5 计时、206.5 提交复 X；缺供 2 × 176.5/60 + 2 × 35/60 = 7.05 MWh。整点复电时 X 要到 245 min | `tests/test_v03.py::test_reserve_shed_and_restore_inside_the_step`、`test_without_within_step_restore_waits_for_the_next_hour` |
| 【v0.3】`basis: "forecast"`：第 1 h 的 F 降为 1 MW | 第 0 h 内 E_res(t) = 4 − t/60，E(t) = 6 − 4t/60，40 min 相交（peak 时 30 min）切 X；100 min fsm-mg 自动切 F；X 仍在 206.5 min 复电；缺供 X 5.55 MWh、F 0.5 MWh | `test_forecast_reserve_follows_the_next_hours` |
| 【v0.3】每主步至多一次复电 | 第 2 h 光伏 6 MW：F 在 125 min 复电后，E 在 151.5 min 越过 X 的门槛，但本步已复电，X 到 180 计时、185 提交 | `test_at_most_one_restore_per_step` |
| 【v0.3】纯离网项目，没有并网点 | 同上一行算例改为 `off_grid`、`soc.bs = 0.15`、不给 `pccSwitchId`：fsm-mg 回放的动作与时刻不变 | `test_off_grid_project_without_pcc` |
| 【v0.3】只设复电门槛（`shedAtReserve: false`） | X 一直供到 SOC 到 soc.shed（60 min）才被 fsm-mg 自动切，F 再放到下限（90 min）被切：一二级负荷没有得到备用 | `test_restore_gate_alone_does_not_hold_the_reserve` |

全年算例的结果（合成数据，`tests/test_fsm_replay.py` 逐项核对）：

| 项目 | 基准年 `case.json` | 压力场景 `case-stress.json` | 【v0.2】全年孤网 `case-island.json` |
|---|---|---|---|
| 负荷电量 | 10 337.446 MWh | 10 337.446 MWh | 10 337.446 MWh |
| 新能源电量 | 1 149.783 MWh | 1 125.863 MWh | 1 149.783 MWh |
| 下网电量 | 9 190.714 MWh | 9 205.627 MWh | 0 |
| 储能放电 / 充电 | 139.272 / 154.382 MWh | 139.105 / 154.196 MWh | 0.132 / 0.239 MWh |
| 柴发电量 | 12.058 MWh | 21.047 MWh | 9 187.771 MWh |
| 孤网时长 | 10.358 h（3 次） | 18.533 h（4 次） | 8 760 h |
| 物理缺供 | 0 | 0 | 0 |
| 与 fsm-mg 账本最大差 | 1.3e-10 MWh | 1.2e-10 MWh | 1.3e-10 MWh |

全年孤网算例里，储能 1 MWh 撑不过第一个夜间，SOC 第一次降到 0.5 时柴发启动，此后一直在线（没有再并网，不会卸载）。

## 适用范围与限制

- 单岛、单套储能、至多一台柴发；只算有功，不含无功和网损。
- 【v0.2】切负荷只按整组、按级。缺额小而最低一级的组大时，切掉的电量远多于缺额；需要更细的颗粒度时，须在 fsm-mg 配置里把负荷拆成更多组（fsm-mg 只有 1～3 级）。连续切除的模型（只切缺额）给出的是缺供下限，按组切除的结果更接近馈线开关的实际操作。
- 【v0.2】复电在主步起点评估、每步至多复一级；复电判据是规则式的试算，没有负荷预测。孤网中 `restoreIslandSoc` 取得太低会在夜间反复切、复。【v0.3】`restoreWithinStep` 只是把复电的起点提前到步内，每步至多一级不变；试算只看本步余下时间，SOC 在门槛附近、光伏逐时起伏时仍可能隔步切、复（`hysteresisSoc` 取大可减少）。
- 【v0.3】一二级负荷备用按保护组峰值功率和固定时长取一个全年不变的能量点，不随季节、负荷预测或光伏预报调整，偏保守；夜长超过 hours 时，保护组到 E_level 仍会被切。只设复电门槛而不在备用点切非保护组（`shedAtReserve: false`）守不住备用：三级负荷复电后会在夜间一直放到 soc.shed。
- 【v0.2】不处理 `soc.bs` 与柴发同时配置的情形（到 SOC_bs 时 fsm-mg 由机组接管参考源）；不处理储备放宽（reserve release）。
- 孤网容量不足且已无可切负荷组时（例如只剩 never 组），只标记 `ISLAND_POWER_SHORT` 或 `ISLAND_ENERGY_SHORT`；这种情况下 fsm-mg 会按自己的规则失电或停算。
- 失网时的接管证据、再并网的同期许可和【v0.2】复电证据是按调度结果自动填写的合成许可，不代表保护、快切、同期的试验结论。
- 相邻失网窗口的间隔不得小于 `minGapMin`（默认 120 min）；柴发还在线时再次失网的情形没有处理。
- 网络约束（电压、热稳）不在本仓库内。潮流越限触发限功率后回写调度，是工作流下一步的内容。
- 需要 fsm-mg 含“长时间轴 SOC 阈值”修复的版本（见 fsm-mg `docs/engine-review.md` 定稿 v1.3）；旧版本在全年回放的后段可能推迟柴发启动令。

## 目录

```
elbalance/dispatch.py     调度规则、储能能量推进、【v0.2】切负荷与复电、【v0.3】一二级负荷备用与步内复电
elbalance/compile.py      编译为 fsm-mg 场景、电量汇总、与账本核对
elbalance/__main__.py     命令行
contracts/                输入契约（JSON Schema）
examples/year-synth/      合成全年算例：曲线生成脚本、基准年、压力场景、【v0.2】全年孤网
tests/                    单元测试、手算验算、fsm-mg 端到端回放；【v0.2】test_v02.py；【v0.3】test_v03.py
```
