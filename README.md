# elbalance — 状态机驱动的风光储荷电力电量平衡测算工具

逐时间步的准稳态（quasi-steady-state）有功平衡测算：风电、光伏、储能（BESS）、分级负荷、外部电网（PCC 交换功率限值）和可调度备用电源（柴发/燃机）。每一步的运行模式与调度策略由**状态机**给出；状态机本体在另一仓库开发，本仓库只定义接口，并自带两个占位实现。

## 1. 快速开始

```bash
pip install -e ".[dev]"
```

```bash
elbalance run examples/demo.yaml -o out/demo
```

```bash
pytest
```

`examples/demo_profiles.csv` 是 `elbalance gen-profile` 生成的**合成曲线**，只用于跑通工具，不代表任何站址的资源水平。

Python 调用：

```python
from elbalance import load_config, simulate, summarize
res = simulate(load_config("examples/demo.yaml"))   # res.timeseries 为逐步结果 DataFrame
print(summarize(res)["indicators"])
```

## 2. 输入

### 2.1 时序数据（CSV）

| 列 | 必需 | 说明 |
|---|---|---|
| `timestamp` | 否 | 有则由其推断步长（须等步长）；无则必须在配置给 `time.dt_h` |
| `pv_kw` 或 `pv_pu` | 否 | 光伏可用出力。`_pu` 的基准为 `pv.capacity_kw` |
| `wind_kw` 或 `wind_pu` | 否 | 风电可用出力。`_pu` 的基准为 `wind.capacity_kw` |
| `load_kw` 或 `load_pu` | 是 | 负荷需求。`_pu` 的基准为 `load.peak_kw` |
| `grid_available` | 否 | 0/1，外部电网是否可用（停电窗口）；缺省恒为 1 |
| 其余任意列 | 否 | 作为 `signals` 原样透传给状态机（电价、调度限电指令等） |

步长任意（1 h / 15 min / 5 min），全年 8760 h 与典型日共用同一引擎，由输入数据长度决定。

### 2.2 系统参数（YAML，完整示例见 `examples/demo.yaml`）

| 节 | 参数 | 单位 | 默认 | 说明 |
|---|---|---|---|---|
| `time` | `dt_h` | h | 由时间戳推断 | 步长 |
| `pv` / `wind` | `capacity_kw` | kW | 0 | `_pu` 曲线的基准 |
| `load` | `peak_kw` | kW | 0 | `load_pu` 的基准 |
| `load.tiers[]` | `name, priority, share` | – | 单级 | 负荷分级；`priority` 越小越重要；`share` 之和为 1 |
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
| `state_machine` | 见第 4 节 | | `rule_based` | |

未知字段会报错，不会被静默忽略。

## 3. 输出

`summary.json`（指标汇总）和 `timeseries.csv`（逐步结果）。逐步结果的功率列均为非负的交流母线侧 kW：
`pv_kw`、`wind_kw`、`curtail_kw`、`load_served_kw`、`shed_forced_kw`、`unserved_kw`、`shed_<分级>_kw`、`bess_charge_kw`、`bess_discharge_kw`、`soc`（步末）、`grid_import_kw`、`grid_export_kw`、`genset_kw`、`dump_kw`、`reserve_kw`、`reserve_short_kw`、`state`、`grid_connected`、`balance_residual_kw`。

### 指标定义

| 指标 | 定义 |
|---|---|
| `curtailment_rate` 弃电率 | 弃电量 / 风光可发电量 |
| `self_consumption_rate` 自发自用率 | (风光实发 − 上网) / 风光实发 |
| `green_share` 绿电占比 | 1 − (下网 + 备用电源) / 实供负荷（自给率口径） |
| `lpsp` 缺电率 | (主动切除 + 缺额切除) / 负荷需求 |
| `bess_equivalent_full_cycles` | 电芯侧放电量 / 额定能量 |
| `reserve_kw` 上备用 | 储能放电裕度 + 下网裕度 + 已允许投入的备用电源裕度 |
| `hours_reserve_short` | 上备用低于需求的小时数 |

`green_share` 是物理电量口径，**不等同于**任何政策考核口径（绿证、绿电直连的自发自用比例要求等），用于申报前须按当地文件重新定义。

## 4. 状态机接口（预留）

接口定义在 `src/elbalance/fsm.py`，版本号 `INTERFACE_VERSION = "0.1"`。每步闭环：

```
引擎 --Observation--> 状态机.step() --Directive--> 引擎按指令做本步平衡
```

**Observation（引擎 → 状态机）**：`step`、`timestamp`、`dt_h`、`pv_avail_kw`、`wind_avail_kw`、`load_demand_kw`、`soc`（步初）、`grid_available`、`prev_state`、`prev`（上一步完整结果行）、`signals`。`obs.as_dict()` 可转纯 dict。

**Directive（状态机 → 引擎）**：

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
| `shed_tiers` | 空 | 主动切除的负荷分级 |
| `params` | 空 | 预留扩展，引擎不解释 |

**外部状态机的三种接入形态**（都不要求对方依赖本包）：`step()` 返回 `Directive`、返回 dict、或**只返回状态名字符串**——后者由配置里的 `state_map` 把状态名映射为策略参数：

```yaml
state_machine:
  type: external
  entry_point: "your_pkg.module:YourStateMachine"   # 类或工厂函数，以 **params 调用
  params: {}
  state_map:
    GRID:   {soc_min: 0.30}
    ISLAND: {grid_connected: false, genset_enabled: true}
```

可运行的例子：`examples/external_fsm.yaml` + `examples/external_fsm_stub.py`。

自带的占位实现：

- `rule_based`：`GRID_NORMAL` / `ISLAND_NORMAL` / `ISLAND_LOW_SOC` 三态，低 SOC 切负荷带滞环。并网时把 SOC 锁在 `reserve_soc` 以上，**即使下网受限导致缺电也不释放备电**——这是占位策略的简化，不是推荐策略。
- `schedule`：按步序号时间表切换，对应"事件/场景序列"的用法。

## 5. 每步的平衡规则

1. 状态机给出指令；先执行 `shed_tiers` 主动切负荷。
2. 储能功率：`auto` 时补净负荷缺额或吸收余电；`setpoint` 时按给定值。均受功率限值和本步可用能量约束。强制放电不会超过"负荷缺额 + 上网限值"。
3. 剩余缺额：下网（受限值）→ 备用电源（若允许；不低于最小技术出力）→ 按优先级切负荷。
4. 剩余余电：上网（受限值）→ 弃风光（按可用出力比例分摊）。
5. 备用电源最小出力顶出的多余功率：储能吸收 → 弃风光 → 假负载 `dump_kw`。
6. 每步校验母线功率闭合，残差写入 `balance_residual_kw`。

## 6. 假设与适用范围

**适用**：规划和可研阶段的容量配置论证、全年电量指标、孤岛持续供电能力、运行策略（状态机）之间的对比。

**不适用 / 未建模**：

- 单母线模型，不含网络潮流、线损、电压与无功，不校核设备载流量和短路水平。
- 准稳态：不反映步长以内的爬坡、频率/电压暂态、并离网切换过程和构网（grid-forming）能力。孤岛"能平衡"不代表"能稳定"，后者需电磁/机电暂态仿真。
- `reserve_kw` 只是容量裕度，未区分响应速度，也未校核最大单台设备故障（N-1）。
- 储能为恒效率模型，不含功率-效率曲线、温度、容量衰减和辅助用电。
- 备用电源不含启动时间、爬坡、燃料库存和最小启停时间。电网失电到备用电源带载之间的间隔需由储能或 UPS 覆盖，本工具不校核。
- 状态机在步初决策，使用本步的风光可用出力和负荷，相当于步内完美预测。
- 无经济性计算（电价可经 `signals` 传给状态机，但不出费用指标）。

## 7. 验算案例

`tests/test_elbalance.py::test_hand_calculation`，可手算复核。条件：Δt = 1 h；储能 100 kWh、±50 kW、η充 = η放 = 0.9、SOC 0.1–0.9、初值 0.5（电芯侧 50 kWh）；下网限值 100 kW，不上网；规则状态机默认参数。

| 步 | 光伏 | 负荷 | 电网 | 计算 | 结果 |
|---|---|---|---|---|---|
| 1 | 150 | 100 | 可用 | 余电 50；可充 min(50, (90−50)/0.9) = 44.44 | 充 44.44，弃电 5.56，步末 90 kWh |
| 2 | 0 | 60 | 可用 | 缺额 60；可放 min(50, (90−10)×0.9) = 50 | 放 50，下网 10，步末 90 − 50/0.9 = 34.44 kWh |
| 3 | 20 | 100 | 停电 | 缺额 80；可放 min(50, (34.44−10)×0.9) = 22 | 放 22，失负荷 58，步末 10 kWh，状态 `ISLAND_NORMAL` |
| 4 | 100 | 100 | 可用 | 源荷平衡 | 全部为 0，状态 `GRID_NORMAL` |

汇总：缺电率 58/360 = 16.11%；弃电率 5.56/270 = 2.06%；绿电占比 1 − 10/302 = 96.69%。

其余测试覆盖：1 h 与 15 min 步长下的能量守恒和限值约束、切负荷优先级、备用电源最小出力处理、`setpoint` 模式边界、外部状态机适配、时间表状态机、输入校验。
