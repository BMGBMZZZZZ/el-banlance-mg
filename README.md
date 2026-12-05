# el-banlance-mg

> 版本 v0.1（初版，全文为本次新增）。示例数据全部是合成的（`dataClass: synthetic`），只用于打通流程，**不能用于工程结论**。

**结论**：本仓库是微电网电力电量平衡的闭环调度宿主（dispatch host）。它把逐时源荷曲线、失网窗口和调度规则编译成 [fsm-mg](https://github.com/BMGBMZZZZZ/fsm-mg) 可以回放的场景，并保证储能能量不越界。两个 8760 h 合成算例（基准年 3 次失网；压力场景 7 天阴雨叠加 4 次失网）经 fsm-mg 回放全程完成，七项电量与 fsm-mg 账本的差不超过 1.4e-10 MWh。

为什么需要它：fsm-mg 只回放事件，不做调度。储能功率、柴发出力要由外部逐时给定；开环给定时，回放会在储能充满或放空处停算。

## 输入与输出

| | 文件 | 内容 |
|---|---|---|
| 输入 | `case.json`（[dispatch-case.v1](contracts/dispatch-case.v1.schema.json)） | 时长与步长、曲线文件、fsm-mg 的设备配置、调度规则、失网窗口 |
| 输入 | `profiles.csv` | 每行一个步长；列名是负荷组和新能源电源的 id；单位 MW |
| 输出 | `scenario.json` | fsm-mg 场景：每段一帧功率分配，外加失网、柴发启停、再并网的动作帧 |
| 输出 | `dispatch.segments.csv` | 逐段功率与段末储能能量 |
| 输出 | `dispatch.report.json` | 电量汇总、动作时刻、越限与弃电小时数 |

符号约定：储能放电为正、充电为负；并网点下网为正；功率 MW，能量 MWh，时间为起点后的分钟。

## 运行

需要 Python ≥ 3.10（无第三方依赖）；回放需要 Node ≥ 22 和 fsm-mg 检出。fsm-mg 的 `main` 将改为 Python 重写版，本仓库依赖的 Node 版在 `legacy/node-v1.8` 分支：`git clone -b legacy/node-v1.8 https://github.com/BMGBMZZZZZ/fsm-mg ../fsm-mg`。

```bash
python -m elbalance compile examples/year-synth/case.json --out out/year-synth
```

```bash
node ../fsm-mg/bin/fsm-mg.cjs out/year-synth/scenario.json --output out/year-synth/fsm.result.json
```

```bash
python -m elbalance verify out/year-synth/dispatch.report.json out/year-synth/fsm.result.json
```

第三条命令逐项比较调度汇总与 fsm-mg 账本，全部一致时退出码为 0，否则为 3。fsm-mg 不覆盖已有的结果文件，重跑前先删除或换文件名。

测试：

```bash
python -m pytest -q
```

## 调度规则（v0.1）

规则式、确定性，不是优化调度。

| 方式 | 规则 |
|---|---|
| 并网 | 1. 充电时段按最大功率充；放电时段只抵下网，不向电网反送。2. 越上网限值时加大充电，越下网限值时加大放电。3. 按段长和能量余量截断储能功率。4. 仍越上网限值则弃新能源；仍越下网限值只记录。5. 放电下限取 `gridReserveSoc`，留给失网桥接 |
| 孤网 | 储能作平衡源。柴发在线时出力 = clamp(净负荷 + 回充功率, min, max)。储能快充满时先降柴发，再弃新能源 |
| 柴发启停 | SOC 降到 `soc.start`（或入孤网时已低于）时 fsm-mg 自动发启动令；宿主按同一判据算出该时刻，再按 `startMs`、`warmMs` 排出启动、暖机、并机反馈。再并网后满足最小运行时间再卸载、分闸、冷却 |
| 压力场景 | `profiles.modifiers` 在指定时段把指定列乘以系数（例如连续阴雨把光伏乘 0.15），与失网窗口叠加 |

储能能量按与 fsm-mg 账本相同的公式推进：dE/dt = P_ch·η_ch − P_dis/η_dis。

## 验算

| 项目 | 手算 | 程序 |
|---|---|---|
| 充电截断：E = 0.6 MWh，E_max = 1.0，η_ch = 0.95，1 h | (1.0 − 0.6) / (0.95 × 1) = 0.4211 MW，小于额定 0.45 MW | `tests/test_dispatch.py::test_hand_check_charge_truncation` |
| 并网放电下限：E = 0.8，预留 0.6，η_dis = 0.95，1 h | (0.8 − 0.6) × 0.95 = 0.19 MW | 同上 |
| 孤网到柴发启动阈值：净负荷 1.248065 MW，E 从 1.0 降到 0.5 | 0.5 × 0.95 / 1.248065 × 60 = 22.835 min | `test_hand_check_soc_start_crossing` |

全年算例的结果（合成数据，`tests/test_fsm_replay.py` 逐项核对）：

| 项目 | 基准年 `case.json` | 压力场景 `case-stress.json` |
|---|---|---|
| 负荷电量 | 10 337.446 MWh | 10 337.446 MWh |
| 新能源电量 | 1 149.783 MWh | 1 125.863 MWh |
| 下网电量 | 9 190.714 MWh | 9 205.627 MWh |
| 储能放电 / 充电 | 139.273 / 154.382 MWh | 139.106 / 154.197 MWh |
| 柴发电量 | 12.058 MWh | 21.047 MWh |
| 孤网时长 | 10.358 h（3 次） | 18.533 h（4 次） |
| 物理缺供 | 0 | 0 |
| 与 fsm-mg 账本最大差 | 1.3e-10 MWh | 1.3e-10 MWh |

## 适用范围与限制

- 单岛、单套储能、至多一台柴发；只算有功，不含无功和网损。
- 孤网容量不足时只标记 `ISLAND_POWER_SHORT` 或 `ISLAND_ENERGY_SHORT`，不做减载；这种情况下 fsm-mg 会按自己的规则减载、失电或停算。
- 失网时的接管证据和再并网的同期许可是按调度结果自动填写的合成许可，不代表保护、快切、同期的试验结论。
- 相邻失网窗口的间隔不得小于 `minGapMin`（默认 120 min）；柴发还在线时再次失网的情形没有处理。
- 下网越限只记录小时数，不处置。
- 网络约束（电压、热稳）不在本仓库内。潮流越限触发限功率后回写调度，是工作流下一步的内容。
- 需要 fsm-mg 含“长时间轴 SOC 阈值”修复的版本（见 fsm-mg `docs/engine-review.md` 定稿 v1.3）；旧版本在全年回放的后段可能推迟柴发启动令。

## 目录

```
elbalance/dispatch.py     调度规则与储能能量推进
elbalance/compile.py      编译为 fsm-mg 场景、电量汇总、与账本核对
elbalance/__main__.py     命令行
contracts/                输入契约（JSON Schema）
examples/year-synth/      合成全年算例：曲线生成脚本、基准年、压力场景
tests/                    单元测试、手算验算、fsm-mg 端到端回放
```
