# R1.3 实时仿真设备模型与机理链路联动 · 实施契约

状态：实施基线（尚未宣称功能验收通过）。分支：`feature/r1-3-realtime-mechanism-linkage`。不得直接修改 main。

## 范围与既有基础
复用 `src/sat_sim/workbench_integration.py`、`src/sat_sim/fault_mechanism_library.py` 和 `src/sat_sim/web/workbench-v2.html`；遵循 `docs/engineering/dt-workbench-redesign-roadmap.md` 的真实数据、时间同步、证据及回退原则。现有故障机理合同不等于可执行物理链路，不能将声明当作仿真结果。

## 统一实时帧合同（拟定 v1）
```json
{
  "schema_version": "realtime-device-link.v1",
  "run_id": "run-identifier",
  "sequence": 1,
  "sim_time_s": 1.0,
  "source": "basilisk",
  "devices": [{"device_id": "battery-1", "subsystem": "eps", "status": "nominal", "signals": {"voltage_v": 28.0}}],
  "links": [{"link_id": "eps-to-adcs", "kind": "electrical_power", "from_device": "battery-1", "to_device": "adcs-1", "value": 15.0, "unit": "W", "evidence_signal": "eps.adcs_power_w"}],
  "events": []
}
```
上述数值仅是格式示例，不得作为实测证据。每条链路必须有真实来源及单位；缺失值应显式标记 unavailable，不能补零或用动画伪造。

## 顺序交付
1. A：盘点现有设备 ID、遥测通道、Basilisk 输出及工作台订阅接口，形成映射表；无映射者显示“未接入”。
2. B：在后端将同一仿真时刻的设备状态与链路物理量组合成帧；提供单调 sequence、run_id、sim_time_s，避免跨运行串帧。
3. C：优先接姿控、供配电、测控三条链路；区分控制指令、执行反馈、物理状态和推断状态，禁止把遥控回执等同于执行成功。
4. D：设备选中联动曲线、链路高亮、事件定位；暂停和单步不推进虚假动画，断连提示数据过期，回放按同一 sim_time_s 对齐。
5. E：正常、设备不可用、缺测、断连重连、乱序帧、遥控拒绝、归档回放场景的自动回归；保存运行 ID、日志、截图和测试输出。

## 门禁
- 所有可视化物理量与后端同帧值一致，单位一致，禁止静态演示冒充真实仿真。
- 乱序帧不得覆盖新帧；不同 run_id 不得混合；断连后显式 stale。
- 链路只有在有可追溯物理量时才显示“实时”；否则标注模型推断或不可用。
- 浏览器桌面 1440×900 与移动 390×844 截图；复核暂停、单步、重连、回放。
- CI 与本机 Basilisk 原生回归均通过后才可将 PR 转 ready；合并 main 和 Release 另行审批。

## 已实现切片（2026-12-10）

- `whole.eps`：独立 EPS 质量域；当前只包含已验证的 SOC、太阳阵输出、净功率、电池储能与容量。
- `whole.comm`：独立通信/数据质量域；覆盖通信活动、发射使能、下传速率、累计交付、存储占用与累计接纳数据。
- `whole.thermal`：独立热控质量域；覆盖载荷温度及电池、姿控、载荷、通信、结构、太阳阵节点热输入。
- 持续工作台已分别轮询 EPS、通信、热控流，显示最新 GOOD 原生样本、仿真时刻与来源序号；质量异常/缺口清除对应旧读数。
- `whole.orbit` 与 `whole.adcs` 继续沿用严格同会话、同 epoch、同参考系和精确仿真时间配对规则。

## 证据边界

- `whole.comm`、`whole.thermal` 的目录字段来自整星原生 capability trace 字段清单；必须由本轮 Basilisk 原生发布测试证明真实帧为 GOOD 且字段实际存在。
- 多条独立流各自显示其仿真时间，不应仅因采样周期相同就声称已经完成跨流精确时刻关联。
- 当前面板是实时遥测与机理读数检视器；尚未构成可点击三维设备模型、完整跨分系统能量/热量因果图或遥控闭环。
- 本轮 CI 完成前，不将新增通信/热控质量域视为通过验收。
## 物理链路扩展与同刻联动（2026-12-10 后续批次）

- EPS 流扩展至原生 PDU 实际交付功率：母线总交付、姿控、载荷、通信和热控加热器支路。工作台逐项显示原生测量；缺失项显示不可用。
- `whole.comm` 与 `whole.thermal` 分别承担通信/数据、热控节点的独立质量域。
- 跨分系统面板仅在 EPS、ADCS、orbit、通信、热控帧同一 session 且 `sim_time_s` 精确相等、各帧质量 GOOD 时显示“同刻快照”；否则各分系统仍可单独显示，不建立跨流联动。
- 该同刻快照是状态共时关联，不自动证明因果关系。物理因果解释仍须依据实际支路功率、热输入和执行/通信输出字段及专门 A/B 实验。
- 最新真实 Basilisk 回归需验证新增 PDU 支路字段均存在且 whole.eps 帧保持 GOOD；在本轮 CI 完成前，不宣布支路链路验收通过。
## 原生支路功率字段纠正（2026-12-10）

- 首次把 `eps.pdu.*_delivered_power_w` 加入整星持续流后，真实 Basilisk `native-live-publication` 返回 INVALID。原因是这些字段虽在 PDU 组件/能力 trace 中声明，但整星持续运行的当前 `branch_power_trace` 仅在配置 BranchPowerLimiter 时生成 limiter recorder 字段；默认持续会话不保证安装 limiter。
- 整星运行时无条件记录的是实际 PowerNode 分支功率 `eps.branch.bus_power_w`、`eps.branch.adcs_power_w`、`eps.branch.payload_power_w`、`eps.branch.comm_power_w`、`eps.branch.heater_power_w`，以及 `eps.branch.total_power_w`。这些由 `branch_actual_*` 消息记录器和母线/电池功率关系形成。
- R1.3 的实时设备链路现改用上述原生实际功率节点测量。`eps.pdu.*` 仅用于 PDU 状态/限制策略，不再冒充未安装 limiter 时的实测交付功率。
- 新增支路功率的 GOOD 帧验证仍需当前修复提交的 Native Basilisk CI 完成后才能验收。
## 运行态设备模型交互切片（2026-12-10）

- 持续工作台新增运行态设备选择器：蓄电池、太阳电池阵、PDU/供电母线、姿控/反作用轮、任务载荷、测控通信/发射机、热控系统。
- 设备详情直接读取独立质量域 GOOD 帧：EPS、ADCS、COMM、THERMAL；逐项显示数值、单位、流 ID、序号和仿真时刻。缺失字段显示不可用，不从配置值补齐。
- 设备选择使用按钮与 `aria-pressed` 表示当前选择；设备详情和关联链路随实时帧刷新。
- 该运行态设备清单不把 P9-M4 Reference CAD 候选绑定到实时遥测。P9-M4 现有规则仍然禁止 Reference CAD candidate 自动升级为 as-built identity、B 系安装坐标或 telemetry binding。
- 当前设备模型是工程语义与实时遥测联动的检视器，不代表所有设备已有经审定的三维安装位置。现有仿真构型视图中的反作用轮几何仍由已校验 TaskSpec 驱动；其他设备的 CAD 节点须独立工程审查后才能进行资产级绑定。
- 同一设备跨多个质量域的读数只有在所有相关帧为 GOOD、同 session、精确相同 `sim_time_s` 时才标记同刻；否则逐流显示并标记未完全同刻。
### 可选机理链路读数

- 设备选择后，面板按该设备列出对应的物理链路读数按钮；按钮显示实际测量值、单位、来源流和序号，支持选择/高亮当前链路。
- 当前可视化的是可追溯的功率节点、热输入、通信活动、下传速率和数据存储读数；没有实际发布的量显示“不可用”，不以示意动画或推断值替代。
- 链路按钮选择仅用于检查对应测量，不构成遥控操作，也不宣称已完成跨分系统因果验证。
## 遥测驱动逻辑拓扑视图（2026-12-10）

- 持续工作台新增整星逻辑机理拓扑 SVG：太阳电池阵→供电母线；母线→姿控/载荷/通信/热控；载荷数据→通信下传；热控/电池节点热输入关系。
- 逻辑边的 `is-observed` 状态由对应 GOOD 原生帧及字段是否存在决定；缺测/非 GOOD 不标为已观测。当前选中设备与选中链路分别高亮，并由 Chromium 交互测试验证。
- 拓扑坐标仅用于表达逻辑连接，不代表设备物理安装位置、布线或 CAD 实装身份；不把示意拓扑冒充三维设备装配模型。
- 资产级三维映射仍受 P9-M4 证据门禁约束：Reference CAD 节点候选须哈希一致、几何审查和独立工程签核后才可能升级；当前不自动建立 telemetry/as-built 绑定。