# elbalance — 状态机驱动的风光储荷电力电量平衡测算工具

逐时间步的准稳态（quasi-steady-state）有功平衡测算：风电、光伏、储能（BESS）、负荷（聚合分级，或 IT 与制冷分开建模）、蓄冷、UPS、外部电网（PCC 交换功率限值）和可调度备用电源（柴发/燃机）。每一步的运行模式与调度策略由**状态机**给出；状态机本体在另一仓库开发，本仓库只定义接口，并自带占位实现和接入示例。

> **v0.2 更新**（接口版本 0.2，默认全部关闭，v0.1 的配置、数据和结果不变）：
> 预测窗口（第 4.2 节）、步内分段与转移表（第 4.3 节）、IT/制冷分开建模、蓄冷与 UPS（第 5 节）。
> 标注「v0.2」的小节为本次新增或改动。

## 1. 快速开始

```bash
pip install -e ".[dev]"
```

```bash
elbalance run examples/demo.yaml -o out/demo
```

```bash
PYTHONPATH=examples elbalance run examples/aidc.yaml -o out/aidc
```

```bash
pytest
```

| 示例 | 内容 |
|---|---|
| `examples/demo.yaml` | v0.1 口径：聚合负荷、规则状态机、全年 1 h |
| `examples/external_fsm.yaml` + `external_fsm_stub.py` | 外部状态机只返回状态名，策略参数写在 `state_map` |
| `examples/aidc.yaml` + `segment_fsm_stub.py`（v0.2） | IT/制冷/蓄冷/UPS + 预测 + 返回步内分段并自带跨步定时器的状态机，30 天 15 min |

`examples/*_profiles.csv` 由 `elbalance gen-profile` 生成，是**合成曲线**；示例里的容量、曲线、时长都是示意值。两者都只用于跑通工具，不能用于工程结论。

Python 调用：

```python
from elbalance import load_config, simulate, summarize
res = simulate(load_config("examples/demo.yaml"))
res.timeseries      # 逐步结果 DataFrame
res.segments        # 多分段步的逐段明细（没有则为 None）
summarize(res)      # 指标汇总 dict
```

## 2. 输入

### 2.1 时序数据（CSV）

| 列 | 必需 | 说明 |
|---|---|---|
| `timestamp` | 否 | 有则由其推断步长（须等步长）；无则必须在配置给 `time.dt_h` |
| `pv_kw` 或 `pv_pu` | 否 | 光伏可用出力。`_pu` 的基准为 `pv.capacity_kw` |
| `wind_kw` 或 `wind_pu` | 否 | 风电可用出力。`_pu` 的基准为 `wind.capacity_kw` |
| `load_kw` 或 `load_pu` | aggregate 模式必需 | 负荷需求。`_pu` 的基准为 `load.peak_kw`。it_cooling 模式下出现会报错（防止重复计入） |
| `it_kw` 或 `it_pu`（v0.2） | it_cooling 模式必需 | IT 负荷，定义在 **UPS 输入侧（母线侧）**，已含 UPS 与配电损耗。基准 `load.it.peak_kw` |
| `other_kw` 或 `other_pu`（v0.2） | 否 | it_cooling 模式下既非 IT 也非制冷的负荷。基准 `load.peak_kw` |
| `ambient_c`（v0.2） | 制冷曲线多于一点时必需 | 环境温度 °C。干球还是湿球，须与制冷曲线的口径一致 |
| `grid_available` | 否 | 0/1，外部电网**整步**是否可用；缺省恒为 1 |
| `fc_*`（v0.2） | `forecast.source: columns` 时必需 | 预测值，见第 4.2 节 |
| 其余任意列 | 否 | 作为 `signals` 原样透传给状态机（电价、调度指令、步内短时停电秒数等） |

步长任意（1 h / 15 min / 5 min），全年与典型日共用同一引擎。

### 2.2 系统参数（YAML）

| 节 | 参数 | 单位 | 默认 | 说明 |
|---|---|---|---|---|
| `time` | `dt_h` | h | 由时间戳推断 | 步长 |
| `pv` / `wind` | `capacity_kw` | kW | 0 | `_pu` 曲线的基准 |
| `load` | `model`（v0.2） | – | `aggregate` | `aggregate` 或 `it_cooling` |
| | `peak_kw` | kW | 0 | `load_pu`（aggregate）或 `other_pu`（it_cooling）的基准 |
| `load.tiers[]` | `name, priority, share` | – | 单级 `all` | 负荷分级；`priority` 越小越重要；`share` 之和为 1 |
| `bess` | `e_rated_kwh` | kWh | 0 | 额定能量（SOC 基准） |
| | `p_charge_max_kw`, `p_discharge_max_kw` | kW | 0 | 交流侧充/放电功率上限 |
| | `eta_charge`, `eta_discharge` | – | 0.95 | 单程效率（含 PCS、升压变） |
| | `soc_min`, `soc_max`, `soc_init` | pu | 0.1 / 0.9 / 0.5 | 硬限值与初值 |
| | `self_discharge_per_h` | 1/h | 0 | 自放电率 |
| `grid` | `connected` | – | true | false = 纯离网系统 |
| | `import_limit_kw` | kW | ∞ | 下网功率上限 |
| | `export_limit_kw` | kW | 0 | 上网功率上限；0 = 并网不上网 |
| `genset` | `p_max_kw`, `p_min_kw` | kW | 0 | 备用电源容量与最小技术出力 |
| `reserve` | `requirement_pu` | pu | 0 | 上备用需求，基准为当步实供负荷 |
| `forecast`（v0.2） | 见第 4.2 节 | | 关闭 | |
| `state_machine` | 见第 4 节 | | `rule_based` | |

it_cooling 模式的 `load.it`、`load.cooling`、`load.ups` 参数见第 5 节。未知字段会报错，不会被静默忽略。

## 3. 输出

`summary.json`（指标汇总）、`timeseries.csv`（逐步结果）、`segments.csv`（v0.2，仅当出现多分段步时，逐段明细）。

逐步结果的功率列均为非负的交流母线侧 kW，步内有分段时为**时间加权平均**（乘以步长即为准确电量）：
`pv_kw`、`wind_kw`、`curtail_kw`、`load_demand_kw`、`load_served_kw`、`shed_forced_kw`、`unserved_kw`、`shed_<分级>_kw`、`bess_charge_kw`、`bess_discharge_kw`、`soc`（步末）、`grid_import_kw`、`grid_export_kw`、`genset_kw`、`dump_kw`、`reserve_kw`（步内最小）、`reserve_short_kw`（步内最大）、`state`（步末）、`grid_connected`（步末）、`balance_residual_kw`。

按功能追加的列（v0.2）：

| 条件 | 列 |
|---|---|
| it_cooling | `it_demand_kw`、`it_served_kw`、`cooling_nominal_kw`（未计蓄冷动作）、`cooling_demand_kw`（计入蓄冷充放后）、`cooling_kwe_per_kwth`、`heat_load_kwth`、`plant_kwth`、`tes_charge_kwth`、`tes_discharge_kwth`、`tes_soc`、`cooling_short_kwth`、`thermal_residual_kwth` |
| 配了 UPS | `ups_charge_kw`、`ups_discharge_kw`、`ups_soc` |
| 配了转移表，或状态机返回过分段列表 | `n_segments`、`transitions`、`island_s`、`unserved_s`、`unserved_max_kw` |

`unserved_kw`、`load_served_kw` 是 UPS 桥接之后的终端口径：UPS 顶住的时段不计失负荷。

### 指标定义

| 指标 | 定义 |
|---|---|
| `curtailment_rate` 弃电率 | 弃电量 / 风光可发电量（含风光脱网时段） |
| `self_consumption_rate` 自发自用率 | (风光实发 − 上网) / 风光实发 |
| `green_share` 绿电占比 | 1 − (下网 + 备用电源) / 实供负荷（自给率口径） |
| `lpsp` 缺电率 | (主动切除 + 缺额切除) / 负荷需求 |
| `bess_equivalent_full_cycles` | 电芯侧放电量 / 额定能量 |
| `reserve_kw` 上备用 | 储能放电裕度 + 下网裕度 + 已允许投入的备用电源裕度 |
| `hours_reserve_short` | 上备用低于需求的小时数（按步计） |
| `pue_proxy`（v0.2） | 实供负荷电量 / 实供 IT 电量。是本模型的母线电量比，**不是**认证口径的 PUE |
| `cooling_load_factor`（v0.2） | 实供制冷电量 / 实供 IT 电量 |
| `it_served_ratio`（v0.2） | 实供 IT 电量 / IT 需求电量 |
| `it_cooled_ratio`（v0.2） | (实供 IT 电量 − 未排出热量 / `heat_pu`) / IT 需求电量：既供上电又得到冷却的比例 |
| `hours_cooling_short`（v0.2） | 存在未排出热量的小时数（按步计） |
| `tes_equivalent_full_cycles`（v0.2） | 蓄冷放冷量 / 蓄冷容量 |
| `ups.*`（v0.2） | 充放电量、放电事件数、单次最长持续时间与最大放电量、最低电量 |
| `substep.*`、`states.transition_counts`（v0.2） | 多分段步数、失负荷事件数与最长持续时间、各类转移次数 |
| `forecast.mae_kw`（v0.2） | `source: columns` 时，各量预测值对实际值的平均绝对误差 |

用到步内分段时，`states.hours`、`hours_islanded`、`hours_unserved` 改按秒统计，`power_kw.unserved_peak` 取步内分段峰值；其余功率峰值仍是步平均值。

`green_share` 是物理电量口径，**不等同于**任何政策考核口径（绿证、绿电直连的自发自用比例要求等），用于申报前须按当地文件重新定义。

## 4. 状态机接口

接口定义在 `src/elbalance/fsm.py`，`INTERFACE_VERSION = "0.2"`。每步闭环，状态机每步只被调用一次：

```
引擎 --Observation--> 状态机.step() --Directive 或分段列表--> 引擎按指令做本步平衡
```

### 4.1 观测量与指令

**Observation（引擎 → 状态机）**。`obs.as_dict()` 给出纯数据 dict，外部状态机不需要依赖本包。

| 字段 | 含义 |
|---|---|
| `step`, `timestamp`, `dt_h` | 步序号、时间戳、步长 |
| `pv_avail_kw`, `wind_avail_kw`, `load_demand_kw` | 本步实际值。it_cooling 下 `load_demand_kw` = 其他 + IT + 名义制冷 |
| `soc` | 步初储能 SOC |
| `grid_available` | 本步外部电网是否可用 |
| `prev_state`, `prev` | 上一步步末状态、上一步完整结果行 |
| `signals` | 时序 CSV 中的其余列 |
| `forecast`（v0.2） | 前瞻窗口，见 4.2；未启用时为空 dict |
| `it_demand_kw`, `cooling_demand_kw`, `ambient_c`, `tes_soc`, `ups_soc`（v0.2） | 对应功能启用时给出，否则为 None |
| `interface_version`（v0.2） | `"0.2"` |

**Directive（状态机 → 引擎）**

| 字段 | 默认 | 含义 |
|---|---|---|
| `state` | 必填 | 状态名，写入结果用于统计 |
| `grid_connected` | true | false = 主动离网。电网不可用时引擎强制离网 |
| `import_limit_kw` / `export_limit_kw` | 沿用配置 | 只能在配置限值内收紧 |
| `bess_mode` | `auto` | `auto` 跟随净负荷；`idle` 闭锁；`setpoint` 按给定功率 |
| `bess_setpoint_kw` | 0 | 正 = 放电，负 = 充电 |
| `allow_grid_charge` | false | `setpoint` 充电时是否允许从电网取电 |
| `soc_min` / `soc_max` | 沿用配置 | 运行 SOC 限值（如并网备电保留），只能在硬限值内收紧 |
| `genset_enabled` | false | 是否允许备用电源投入 |
| `shed_tiers` | 空 | 主动切除的负荷分级（it_cooling 下可用 `it`、`cooling`） |
| `params` | 空 | 预留扩展，引擎不解释 |
| `duration_s`（v0.2） | 无 | 步内分段时长；缺省 = 占满本步剩余时间 |
| `re_enabled`（v0.2） | true | false = 风光脱网（防孤岛跳闸、母线失压、重并网延时），可用出力记为弃电 |
| `tes_mode`（v0.2） | `auto` | `auto` 不主动充放、仅用余量回充；`setpoint` 按给定冷量 |
| `tes_setpoint_kwth`（v0.2） | 0 | 正 = 放冷，负 = 充冷（与 `bess_setpoint_kw` 同号约定） |

未配置的功能对应的字段不起作用。

**`step()` 的返回形态**（都不要求依赖本包）：`Directive`、dict、只返回状态名字符串（由 `state_map` 映射为策略参数），或 v0.2 新增的分段列表（见 4.3）。

```yaml
state_machine:
  type: external
  entry_point: "your_pkg.module:YourStateMachine"   # 类或工厂函数，以 **params 调用
  params: {}
  state_map:
    GRID:   {soc_min: 0.30}
    ISLAND: {grid_connected: false, genset_enabled: true}
```

自带的占位实现：

- `rule_based`：`GRID_NORMAL` / `ISLAND_NORMAL` / `ISLAND_LOW_SOC` 三态，低 SOC 切负荷带滞环。并网时把 SOC 锁在 `reserve_soc` 以上，**即使下网受限导致缺电也不释放备电**——这是占位策略的简化，不是推荐策略。
- `schedule`：按步序号时间表切换。

### 4.2 预测（v0.2）

| 参数 | 默认 | 含义 |
|---|---|---|
| `forecast.horizon_h` | 0（关闭） | 前瞻时长，须为步长整数倍 |
| `forecast.source` | `perfect` | `perfect` 用未来实际值（策略效果的上界）；`persistence` 用滞后的实际值（无预测数据时的朴素基准）；`columns` 用 CSV 的 `fc_*` 列，缺列报错、不回退 |
| `forecast.persistence_lag_h` | 24 | 0 = 保持当前值；否则取"同一时刻、整数个滞后周期之前"的最近实际值。24 h 是常用的朴素基准，不是标准规定 |
| `forecast.grid` | `none` | `none` 不提供电网可用性预测（非计划停电不可预见）；`perfect` 用于计划停电；`columns` 用 `fc_grid_available` |
| `forecast.signals` | 空 | 需要前瞻的 `signals` 列名；有 `fc_<名>` 列则用它，否则用实际列 |

- `obs.forecast` 的键：`pv_avail_kw`、`wind_avail_kw`、`load_demand_kw`；it_cooling 下另有 `it_demand_kw`、`cooling_demand_kw`、`ambient_c`；以及 `grid_available`、`signals: {名: [...]}`。
- 值是普通列表，第 j 个元素（从 0 起）对应第 `step+1+j` 步。数据末尾窗口**截短，不补值**。
- `source: columns` 需要的列：`fc_pv_kw|pu`、`fc_wind_kw|pu`、`fc_load_kw|pu`（it_cooling 下为 `fc_it_kw|pu`、`fc_other_kw|pu`、`fc_ambient_c`），仅对实际值列存在的量要求。每个目标时刻一个预测值，写在该时刻所在的行。
- 引擎自身不使用预测，平衡始终按实际值计算。状态机对**当前步**仍看到实际值。

### 4.3 步内分段（v0.2）

状态机内部有秒级或毫秒级的切换逻辑时，每步返回一个按时间顺序的分段列表。每段是一条指令加 `duration_s`，最后一段占满剩余时间；跨步的定时器由状态机自己维护。

```python
[{"state": "TRANSFER", "duration_s": 12, "grid_connected": False, "bess_mode": "idle", "re_enabled": False},
 {"state": "GENSET_START", "duration_s": 48, "grid_connected": False},
 {"state": "ISLAND_GENSET", "grid_connected": False, "genset_enabled": True}]
```

- 引擎对每段用同一套平衡规则计算一次（区间长度取该段时长），储能、蓄冷、UPS 的能量逐段传递，功率按时间加权聚合成一行。平衡对功率是线性的，聚合后仍严格闭合。
- 秒级分段里储能通常受功率额定值约束而不是能量约束。
- 母线失压段的写法：`grid_connected: false`、`bess_mode: idle`、`genset_enabled: false`、`re_enabled: false`。哪些电源在该段退出由状态机声明，引擎不判断是否存在构网电源。
- 校验：非末段必须带 `duration_s`；各段之和不得超过步长；末段若带时长须等于剩余时长；字符串只能作末项；零时长段合法（只计入状态转移）；每步分段数不超过 `max_segments`（默认 256）。
- `grid_available = 0` 表示**整步**无电网，引擎强制所有分段离网。步内短时停电的做法：`grid_available` 保持 1，另给一个信号列（如 `grid_outage_s`），由状态机转成离网分段。

**转移表**：只能返回步末状态名的状态机，可用 YAML 表在状态切换时自动插入过渡段。

```yaml
state_machine:
  transitions:
    - from: "GRID*"          # fnmatch 模式，缺省 "*"
      to: "ISLAND*"
      via:
        - {state: TRANSFER, duration_s: 12, grid_connected: false, bess_mode: idle, re_enabled: false}
        - {state: GENSET_START, duration_s: 48, grid_connected: false}
```

- 状态机返回单一结果、且状态不同于上一步步末状态时，按顺序取第一条匹配的规则，过渡段放在**步初**。
- `via` 各段经 `state_map` 加显式字段解析，**不从目标状态继承任何字段**。
- `via` 总时长不小于步长时报错；跨步序列须由状态机用分段列表实现（参见 `examples/segment_fsm_stub.py`）。
- 本工具不内置任何转移时长，都是项目数据。

## 5. IT 与制冷分开建模（v0.2）

`load.model: it_cooling` 启用。

| 参数 | 单位 | 默认 | 说明 |
|---|---|---|---|
| `load.it.peak_kw` | kW | 0 | `it_pu` 的基准 |
| `load.it.priority` | – | 0 | IT 的切除优先级 |
| `load.it.heat_pu` | kWth/kWe | 1.0 | 每 kW IT 电功率的发热量，须大于 0；1.0 即能量守恒，不是经验值 |
| `load.cooling.priority` | – | 1 | 制冷的切除优先级，**必须大于** `it.priority`（先切制冷后切 IT） |
| `load.cooling.kwe_per_kwth` | [[°C, kWe/kWth], …] | 必填 | 制冷系统（冷机、冷却塔、水泵、末端）单位冷量电耗随环境温度的曲线。分段线性，区间外取端点值，只给一点即常数。低温端即自然冷却 |
| `load.cooling.aux_kwe_per_kwth` | kWe/kWth | 0 | 蓄冷放冷无法替代的部分（末端风机、二次泵）。0 是中性值但偏乐观，配蓄冷时应按项目数据填写。曲线各点须不小于此值 |
| `load.cooling.tes.e_rated_kwhth` | kWhth | 0 | 可用冷量；0 = 无。可以是蓄冷罐，也可并入允许温升对应的热惯性预算。水：1 m³·K = 1.163 kWhth（物性常数） |
| `load.cooling.tes.q_discharge_max_kwth` | kWth | ∞ | 最大放冷速率（另受排热量限制） |
| `load.cooling.tes.q_charge_max_kwth` | kWth | ∞ | 最大充冷速率。∞ 表示只受余量限制，应按机组富余容量填写 |
| `load.cooling.tes.soc_init` | pu | 1.0 | 初始状态（假设应急蓄冷平时保持满） |
| `load.cooling.tes.loss_per_h` | 1/h | 0 | 静态损失率 |
| `load.ups.e_kwh` | kWh | 0 | UPS 负荷侧可用电量（额定功率 × 后备时间）；0 = 无。初始为满 |
| `load.ups.recharge_kw` | kW | `e_kwh > 0` 时必填 | 从母线回充的最大功率。项目数据，不提供默认值 |
| `load.ups.tiers` | – | it_cooling 下 `[it]` | UPS 所带负荷分级；aggregate 模式下配 UPS 时必填。含 `cooling` 时必须同时含 `it` |

**模型**

- 制冷电功率：`P_cool = aux·Q + (e(T) − aux)·(Q − q)`。Q 为 IT 发热量（kWth），e(T) 为曲线值，q 为蓄冷放冷量（充冷为负）。蓄冷每放 1 kWth 节省 `e(T) − aux` 的电功率，低温时节省得少。
- `it`、`cooling` 作为保留分级接入切负荷机制，输出 `shed_it_kw`、`shed_cooling_kw`，`rule_based` 等状态机无需改动。
- 热平衡每个区间结算一次：`IT 发热 + 蓄冷充冷 = 机组排热 + 蓄冷放冷 + 未排出热量`。未排出热量记入 `cooling_short_kwth`，**引擎不会因此跳 IT**。
- UPS 是母线上的无损小储能：只为所带分级的**缺额切除**做桥接（主动切除不桥接），回充是可被优先停掉的负荷。只限电量，不限功率。

## 6. 每个区间的平衡规则

"区间"是整步，或步内的一个分段。

1. 状态机给出指令；先执行 `shed_tiers` 主动切负荷。蓄冷为 `setpoint` 时按给定冷量确定制冷电功率。UPS 未满时提出回充请求（计入需求）。
2. 储能功率：`auto` 时补净负荷缺额或吸收余电；`setpoint` 时按给定值。均受功率限值和本区间可用能量约束。强制放电不会超过"负荷缺额 + 上网限值"。
3. 剩余缺额：下网（受限值）→ 备用电源（若允许；不低于最小技术出力）。
4. 仍有缺额时依次：停 UPS 回充 → 蓄冷放冷以减少制冷电耗（先于任何切负荷）→ 按优先级切负荷 → UPS 对所带分级的被切部分做桥接。
5. 剩余余电：上网（受限值）→ 弃风光（按可用出力比例分摊）。
6. 备用电源最小出力顶出的多余功率：储能吸收（`bess_mode: idle` 时跳过）→ 弃风光 → 假负载 `dump_kw`。
7. 蓄冷回充（仅 `auto` 且本区间无缺额）：依次取弃电、假负载、上网电量、下网裕度；不动储能和备用电源。
8. 热平衡结算；更新储能、蓄冷、UPS 的能量。校验母线功率与热量闭合，残差写入 `balance_residual_kw`、`thermal_residual_kwth`。

## 7. 假设与适用范围

**适用**：规划和可研阶段的容量配置论证、全年电量指标、孤岛持续供电能力、切换过程的电量后果、运行策略（状态机）之间的对比。

**不适用 / 未建模**：

- **电气**：单母线，不含网络潮流、线损、电压与无功，不校核载流量和短路水平。任何暂态、频率与电压、保护与涌流、短时过载能力都不在范围内。孤岛"能平衡"不代表"能稳定"。孤岛分段里是否有构网（grid-forming）电源由状态机声明，引擎不校核。
- **时间**：整步的分段在步初一次定出，步内由 SOC 耗尽等引发的状态变化要到下一步才反映——孤岛场景建议用 15 min 或更短步长。风光和负荷在步内视为恒定。步内任意时刻的事件需由状态机编码成分段。
- **预测**：确定性单值预测，每个目标时刻一个值，不含随提前量变化的精度、概率预测和内置误差生成器。状态机对当前步仍看到实际值。
- **备用**：`reserve_kw` 只是容量裕度，未区分响应速度，也未校核最大单台设备故障（N-1）。
- **储能**：恒效率，不含功率-效率曲线、温度、容量衰减和辅助用电。
- **备用电源**：不含爬坡、分级带载、启动失败、燃料库存和最小启停时间；启动过程由状态机用分段表达。
- **制冷**（v0.2）：
  - 不把室温或冷却液温度作为状态量，失冷后 IT 不会自动跳闸。**必须同时看 `it_served_ratio` 和 `it_cooled_ratio`**，前者为 1 不代表 IT 可以持续运行。
  - 蓄冷在冷机失电时仍可放冷，其循环泵和末端风机**假定由 UPS 或关键母线供电，且这部分电耗忽略不计**。若设计上二次泵不在保障电源上，冷机重启穿越类的结论不成立。
  - 不含冷机部分负荷曲线、台数控制、最小运行时间和机组容量上限（输出 `plant_peak_kwth` 供人工比对）。
  - 蓄冷罐与热惯性预算合并为一个缓冲；充冷与供冷用同一条电耗曲线。
- **IT**（v0.2）：不含可中断或可延迟的算力负荷；制冷总是先于 IT 被切，没有 IT 与制冷的耦合切除。
- **UPS**（v0.2）：无损，不限功率，不含后备时间随负载率的变化和电池衰减。
- **经济性**：不计算（电价可经 `signals` 传给状态机，但不出费用指标）。

## 8. 验算案例

全部可手算复核，与测试逐项对应。除 A 外均为 v0.2 新增，位于 `tests/test_v02.py`。

**公共条件**（A、F2、S1、S2）：储能 100 kWh、±50 kW、η充 = η放 = 0.9、SOC 0.1–0.9、初值 0.5（电芯侧 50 kWh）；下网限值 100 kW，不上网。

### A. 基本平衡（`tests/test_elbalance.py::test_hand_calculation`）

Δt = 1 h，规则状态机默认参数。

| 步 | 光伏 | 负荷 | 电网 | 计算 | 结果 |
|---|---|---|---|---|---|
| 1 | 150 | 100 | 可用 | 余电 50；可充 min(50, (90−50)/0.9) = 44.44 | 充 44.44，弃电 5.56，步末 90 kWh |
| 2 | 0 | 60 | 可用 | 缺额 60；可放 min(50, (90−10)×0.9) = 50 | 放 50，下网 10，步末 90 − 50/0.9 = 34.44 kWh |
| 3 | 20 | 100 | 停电 | 缺额 80；可放 min(50, (34.44−10)×0.9) = 22 | 放 22，失负荷 58，步末 10 kWh |
| 4 | 100 | 100 | 可用 | 源荷平衡 | 全部为 0 |

汇总：缺电率 58/360 = 16.11%；弃电率 5.56/270 = 2.06%；绿电占比 1 − 10/302 = 96.69%。

### F2. 预测到停电后提前充电（`test_F2_…`）

数据同 A，`forecast: {horizon_h: 2, grid: perfect}`。状态机规则：预测窗口内有停电则以 50 kW 充电（允许电网充电）。

| 步 | 状态 | 计算 | 结果 |
|---|---|---|---|
| 1 | PRECHARGE | 余电 50；充 44.44 | 弃电 5.56，步末 90 kWh |
| 2 | PRECHARGE | 已满，不放电 | 下网 60，步末 90 kWh |
| 3 | ISLAND | 缺额 80；可放 min(50, 80×0.9 = 72) = 50 | 失负荷 30，步末 34.44 kWh |
| 4 | GRID | 源荷平衡 | 全部为 0 |

失负荷由 58 kWh 降到 30 kWh，缺电率 30/360 = 8.33%。

### S1. 失电 → 切换 → 柴发启动（`test_S1_…`）

Δt = 0.25 h（900 s），负荷 100 kW，第 2 步光伏 30 kW 且电网失电；柴发 200 kW、最小出力 0。第 2 步返回第 4.3 节的三段列表（时长为示意值）。

| 分段 | 时长 | 平衡 | 失负荷 | 电芯能量 kWh |
|---|---|---|---|---|
| TRANSFER | 12 s | 母线失压，光伏 30 脱网记弃电 | 100 kW | 50 |
| GENSET_START | 48 s | 光伏 30 + 储能 50（功率限制） | 20 kW | 50 − 50/0.9×48/3600 = 49.259 |
| ISLAND_GENSET | 840 s | 光伏 30 + 储能 50 + 柴发 20 | 0 | 49.259 − 50/0.9×840/3600 = 36.296 |

该步聚合：光伏 30×888/900 = 29.6，弃电 0.4，储能放电 50×888/900 = 49.33，柴发 20×840/900 = 18.67，失负荷 (100×12 + 20×48)/900 = 2.4 kW（0.6 kWh），实供 97.6 kW；失负荷持续 60 s、步内峰值 100 kW；转移 3 次。

`test_S1b_…`：同一场景改用 `schedule` 状态机加转移表，结果与 S1 完全一致。

### S2. S1 加一台容量不足的 UPS（`test_S2_…`）

`ups: {tiers: [all], e_kwh: 0.5, recharge_kw: 10}`。

| 分段 | UPS | 结果 |
|---|---|---|
| TRANSFER | 缺额 100；可放 min(100, 0.5/(12/3600) = 150) = 100 | 失负荷 0；剩 0.1667 kWh |
| GENSET_START | 缺额 20；可放 min(20, 0.1667/(48/3600) = 12.5) | 失负荷 7.5 kW；电量耗尽 |
| ISLAND_GENSET | 回充 min(10, 0.5/(840/3600) = 2.143) | 柴发 22.143 kW；充满 |

该步聚合：UPS 放电 = 充电 = 2.0 kW，失负荷 7.5×48/900 = 0.4 kW，持续 48 s。

### L1. 制冷随气温变化、蓄冷应急与回充（`test_L1_…`、`test_L1c_…`）

Δt = 1 h；IT 1000 kW；曲线 [[10, 0.10], [30, 0.30]]，aux 0.05；气温 10/20/30/20 °C；蓄冷 1000 kWhth、±500 kWth、初值 0.5；下网限值 1200 kW。

| 步 | T | e | e − aux | 计算 | 制冷 kW | 下网 kW | 蓄冷 kWhth |
|---|---|---|---|---|---|---|---|
| 1 | 10 | 0.10 | 0.05 | 名义 100；裕度 100；回充需 0.05×500 = 25 | 125 | 1125 | 1000 |
| 2 | 20 | 0.20 | 0.15 | 名义 200；合计 1200；已满 | 200 | 1200 | 1000 |
| 3 | 30 | 0.30 | 0.25 | 名义 300；缺 100；放冷 min(100/0.25, 500) = 400 kWth | 200 | 1200 | 600 |
| 4 | 20 | 0.20 | 0.15 | 合计 1200；无裕度不回充 | 200 | 1200 | 600 |

汇总：下网 4725 kWh，`pue_proxy` = 4725/4000 = 1.181，无失负荷。

无蓄冷对照（L1c）：第 3 步制冷被切 100 kW，实供比例 2/3，机组排热 666.7 kWth，未排出热量 333.3 kWth；`it_served_ratio` = 1.0 而 `it_cooled_ratio` = (4000 − 333.3)/4000 = 0.9167。

`test_L2_…`：蓄冷设定值与下网限值的组合（计划放冷 300 kWth 不够，自动加到 400 kWth）。

### C1. 三项功能组合：切换、柴发启动、冷机重启（`test_C1_…`）

Δt = 0.25 h；IT 1000 kW；e = 0.25、aux = 0.05（节省系数 0.20）；蓄冷 100 kWhth（满）；UPS 20 kWh、回充 100 kW、带 IT；储能 2000 kWh、±600 kW、η = 1、初值 0.5；柴发 1500 kW。第 2 步失电。

| 分段 | 电 | 热 | 分段末 |
|---|---|---|---|
| TRANSFER 3 s | 缺 1250；蓄冷全额放冷后制冷只剩辅机 50；切制冷 50、IT 1000；UPS 桥接 1000 | 蓄冷放 1000 kWth | 蓄冷 99.17，UPS 19.17 |
| GENSET_START 27 s | 储能 600；切制冷 50、IT 400；UPS 桥接 400 | 蓄冷放 1000 | 蓄冷 91.67，UPS 16.17 |
| CHILLER_RESTART 300 s | 制冷 250 主动切除；UPS 回充 46；储能 600 + 柴发 446 | 蓄冷放 1000 | 蓄冷 8.33，UPS 20 |
| ISLAND 570 s | 需求 1250；储能 600 + 柴发 650 | 机组排热 1000 | – |

该步聚合：失负荷 50×30/900 = 1.667 kW（只有制冷辅机），IT 不失电；UPS 放电事件 30 s、3.83 kWh；未排出热量 0。读法：1000 kWth 负荷穿越 300 s 冷机重启需要 83.3 kWhth 冷量，另加切换与柴发启动时间。

复电后（第 3 步）用下网裕度回充：366.7 kWth × 0.20 = 73.3 kW。

### 其余测试

1 h 与 15 min 步长下全功能开启的闭合检验（母线与热量残差、储能/蓄冷/UPS 台账、限值、切除顺序）；it_cooling 取平坦曲线时与等价的 aggregate 分级结果一致；预测窗口内容与 persistence 取值；分段的各种返回形态与校验；跨步的失负荷事件合并计数；配置校验；全年 15 min（35,040 步）运行时间。
