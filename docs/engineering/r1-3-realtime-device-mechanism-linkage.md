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
## 展示策略调整：艺术化程序化设备模型（2026-12-10）

- R1.3 演示优先视觉辨识度和实时状态表达，不以 CAD 高精度复现作为前置条件。原先 CAD 资产候选不作为视觉模型依赖；只有未来明确需要工程安装核对时才走 CAD 资产审查。
- 当前持续工作台使用程序化 SVG 艺术化设备示意：太阳翼网格、能源舱/母线、蓄电池、姿控反作用轮、载荷光学镜头、通信天线和热控散热器。比例和布局为视觉表达，不代表实装尺寸、安装坐标或布线。
- 功率、数据、热链路使用不同视觉色彩和动态流动样式；只有对应原生 GOOD 遥测字段存在时才显示 observed 动效，选择设备/链路分别高亮。无效/缺测状态不触发 active flow。
- 该模型是可交互的展示模型，不是 CAD 装配或高保真三维数字样机。后续若需要更强空间感，可在不改变遥测绑定合同的前提下升级为 Three.js 程序化低多边形模型。
## 艺术化设备拓扑的直接交互（2026-12-11）

- 设备节点本身支持鼠标点击和键盘 Enter/Space 选择；机理链路本身支持鼠标点击和键盘 Enter/Space 选择。
- SVG 节点与侧边设备清单共用同一 `selectedMechanismDevice` 状态；SVG 路径与链路读数按钮共用同一 `selectedMechanismLink` 状态，选中状态同步高亮。
- 所有 SVG 设备节点/链路提供按钮语义、键盘焦点和可访问名称；观测状态与选中状态分开表达。
- 当前采用带渐变、光学/结构细节和动态流线的程序化 SVG 2.5D 演示模型。该模型优先视觉表达，不依赖 CAD，不代表实装几何或安装坐标。
## Three.js 程序化整星实时模型（2026-12-11）

- 在持续工作台新增独立 Three.js WebGL 视口，使用项目本地 `three` import map，不依赖 CAD/GLB。模型由程序化几何组成：中央舱体、分片光伏太阳翼、蓄电池模块、三组反作用轮、光学载荷、抛物面通信天线、热控散热器及背景星场。
- 模型可拖动旋转和滚轮缩放。反作用轮角速度直接使用 `whole.adcs` GOOD 帧中的 `adcs.rw.measured_speed_rad_s_i` 积分驱动；供电/热控链路粒子只在对应 `whole.eps` GOOD 测量字段存在时显示；通信下传粒子使用 `whole.comm` GOOD 的 `comm.downlink_bps` 显示相对流动强度。
- Three.js 视口支持射线拾取设备和链路，选择事件与二维设备/链路检查器共享状态。视觉流速为测量量的归一化展示映射，不是物理能量传播速度；模型比例和坐标是演示表达，不代表真实安装几何。
- 未取得 GOOD 帧或测量字段缺失时，对应链路粒子隐藏；不从设备配置或动画默认值伪造遥测。
- 增加 JS 合同测试覆盖 WebGL renderer、相机、反作用轮转速/通信速率/功率遥测绑定、射线拾取及选择事件；Chromium 测试检查画布可见并确认 Three.js 模块初始化。
- Three.js 模型支持 Raycaster 直接拾取设备/链路，并通过自定义事件同步到工作台设备详情和链路检查器；模型选择 API 也复用同一事件通道。
- 流动粒子与“测量存在”分开：GOOD 零功率/零下传速率仍可显示已观测链路，但不播放流动粒子，避免把零值视觉化为活动传输。系统启用 `prefers-reduced-motion` 时不启动连续动画循环。

## 仿真时钟驱动动画修正（2026-12-11）

- 原 Three.js 动画循环按浏览器 `requestAnimationFrame` 的墙钟时间持续累积反作用轮转角，即使 Basilisk 会话暂停也会继续转动。本轮改为仅在接收新的、同源连续 GOOD 遥测帧时按 `sim_time_s` 差值积分；不再按浏览器墙钟推进。
- 严格检查同一 session/stream、sequence 递增且连续、仿真时间递增、无 sequence gap；断连、质量异常、重放倒退、序号跳跃均不跨缺口积分。
- 功率/通信流动粒子的位置同样由对应流的仿真时间差推进；GOOD 零功率/零速率不推进，暂停后保持位置不动。
- 此处的粒子相位仍是视觉归一化映射，并非能量传播速度；没有连续样本时宁可不推进，也不凭空补齐轨迹。
- 新增 JS 合同门禁，禁止重新引入按 `requestAnimationFrame(now)` 墙钟积分的反作用轮和流动粒子逻辑。完整 Chromium 真实时间控制验收仍需补齐。


## 仿真时间可执行验收（2026-12-11）

- 将 Three.js 运动时间增量判定提取为纯函数 `simulationFrameDelta(previous, incoming)`，通过 Node `vm` 执行实际生产代码片段，而不再只做源码字符串匹配。
- 测试覆盖：首帧不积分、连续 GOOD 帧积分、暂停同帧不积分、单步推进、时间倒退、序号缺口、显式 gap、跨 session、跨 stream、INVALID/UNAVAILABLE、NaN 时间及负序号。
- 该测试证明时钟判定合同；尚不能代替 Chromium + 真实 Basilisk 暂停/单步/恢复端到端验收。


## Chromium 三维动画动态验证（2026-12-11）

- Three.js 模型新增只读 `diagnostics()`，返回反作用轮角度、链路粒子相位、已观测/活动状态和流仿真时间，不提供对物理状态的写接口。
- Chromium 测试在真实 WebGL 画布中注入**明确标记为测试夹具**的连续 GOOD 帧、重复暂停帧、INVALID 帧及零功率帧，检查转角积分、粒子相位推进/停止、异常帧不推进和零值活动状态关闭。
- 该测试验证浏览器渲染模型的时间驱动行为，不替代 Basilisk 原生数据源真实性、故障传播或真实暂停/恢复遥控闭环验收。


## 乱序遥测时间基线保护（2026-12-11）

- 对同一会话和流的重复帧、迟到旧序号或非递增仿真时间，保留最近已接受的时钟基线，不允许旧帧倒置基线后让下一帧产生虚假角位移。
- 对真正的序号缺口，仍以新帧建立基线但不跨缺口积分；下一个连续 GOOD 帧可恢复正常积分。切换 session/stream 时独立重置基线。
- Node 生产函数测试增加乱序旧帧后继续单步的断言；最新 CI 结果需重新验收。


## 迟到遥测的显示态一致性（2026-12-11）

- 时钟基线拒绝旧包之外，Three.js 的设备读数缓存也必须拒绝同源、重复序号或非递增仿真时间的 GOOD 包。否则虽然动画不倒退，显示读数仍可能被迟到包覆盖，造成虚假链路活动。
- 本轮在 Three.js `update()` 入口增加同源旧包忽略；INVALID/UNAVAILABLE 仍按质量策略清除状态，跨会话由新的源基线处理。
- 只读诊断接口补充链路读数；Chromium 夹具测试注入旧序号和夸大功率，断言反作用轮角度、功率读数和流时间均不倒退。


## 真实 Basilisk 暂停—恢复—单步回归（2026-12-11）

- 在 `tests/test_native_sampling_contract.py` 的真实默认整星持续会话测试中，已覆盖 start → pause → step(6 quanta) → resume → pause → step(1 quantum) → stop。
- 通过 `/interactive/sessions/{id}/control` 的实际 HTTP 控制端点驱动原生会话，检查 resume 返回 RUNNING、pause/step 返回 PAUSED，单步后 `whole.continuous` 最新 `sim_time_s` 精确增加一个 0.5 s quantum，且遥测时间严格递增。
- 该测试与 Chromium 测试夹具分层：前者证明原生 Basilisk 会话控制和时间发布；后者证明 Three.js 消费帧时的角位移/粒子相位行为。两者合并构成控制面与视觉消费端的证据，但仍不是硬件在环测试。


## EPS 支路卸载—恢复原生功率节点 A/B（2026-12-11）

- 扩展 `tests/interactive/test_command_adapters.py::test_eps_branch_limit_command_changes_native_power_delivery_and_can_restore_it`：在同一真实 `UnifiedPersistentRuntime` 中先记录姿控支路基线，再通过原生 `eps.branch.limit.set` 将姿控支路限额设为 0 W，最后恢复至 50 W。
- 除验证 PDU limiter 的 requested/delivered/limited 量外，新增检查实际 PowerNode recorder 映射的 `eps.branch.adcs_power_w`：基线必须为正，限额为零时实际支路功率为零且低于基线，恢复后重新为正并回到基线容差范围。
- 该测试验证原生功率节点确实随供电限制变化，不仅验证 limiter 内部报告；仍属于同一仿真会话内的命令前/故障/恢复对照，不等同于整星多分系统因果实验报告。


## R1.3 载荷与通信供电支路原生 A/B/A 实验（2026-12-11）

- 在真实 `UnifiedPersistentRuntime` 增加参数化的 payload、comm 支路测试：正常基线 0.5 s → `eps.branch.limit.set` 限额 0 W、观测 1.0 s → 恢复 100 W、观测 1.5 s。
- 分别验证 `eps.pdu.<branch>_requested_power_w`、`eps.pdu.<branch>_delivered_power_w` 与实际 `eps.branch.<branch>_power_w`：基线实际功率为正，卸载后实际功率为零，恢复后实际功率为正且接近基线。
- 这些断言检查原生 PowerNode 支路功率，不将 PDU 命令 ACK 或限额配置误当成真实交付。尚未由该测试证明载荷数据生成率或通信下传速率必然响应；这两条因果链须另行验收。
- 最新提交尚待 CI 验证；热控加热器支路在有正功率需求的明确工况下再做成对实验，避免默认加热器关闭时产生虚假的故障响应结论。


## 通信供电卸载对下传功能的响应验收（2026-12-11）

- 通信支路实验显式建立 `mission_downlink_request=on_request`、地面站网络和站点选择，并将正常基线采样延后至 1.0 s，避免把无地面站/无下传需求的零负载状态误判为供电支路响应。
- 在通信支路限额 0 W 时，除验证 `eps.branch.comm_power_w` 实测为零外，进一步检查 `comm.transmitter.actual_rf_power_w` 和 `comm.downlink_rate_bps` 均为零；恢复 100 W 后，验证实际 RF 功率与下传速率重新为正，且支路功率回到正常基线容差范围。
- 该实验将供电节点、发射机实际 RF 输出和下传速率串联为可测响应链。当前提交待 CI 运行验证，不能提前认定结果通过。


## 通信支路实验方法修正（2026-12-11）

- CI 暴露通信支路 `BranchPowerLimiter` 在当前原生整星默认构型中并非可安装/可遥控的限制器；将 `comm` 放入 `pdu_branch_power_limits_w` 会在 runtime prepare 阶段 abort。该失败不是通信支路本身无功率，而是实验使用了未支持的 limiter 注入方式。
- 不再用未安装的通信 limiter 做实验。通信功能响应改用已有且受支持的 `comm_data.downlink.set` 原生命令切换通信负载：先在可见地面站/有效请求工况测量 `eps.branch.comm_power_w`、实际 RF 功率和下传速率；关闭下传请求后检查通信 PDU 支路功率、实际 RF 输出和速率归零；重新开启后检查三者恢复。
- `eps.branch.limit.set` 的原生功率节点 A/B/A 实验目前只保留已确认安装限制器的 ADCS 支路；载荷支路功率实验单独保留其已验证构型。通信功能卸载与恢复属于原生负载开关实验，不再错误表述为 limiter 故障注入。


## 载荷供电—数据生成—恢复链路 A/B/A（2026-12-11）

- 扩展现有 `test_payload_observation_and_persistent_rate_commands`：在待机基线启动 350 kbit/s 载荷观测，确认实际 `eps.branch.payload_power_w`、`payload.active`、`payload.generated_bps` 和数据存储均为有效值。
- 通过原生 `eps.load.set` 关闭 payload 负载，验证 PDU 使能为 0、实际 PowerNode 支路功率为 0、载荷活动和数据生成率停止；重新使能后，验证支路功率恢复、载荷活动恢复、生成率回到 350 kbit/s，存储数据继续增长。
- 这是已安装原生负载开关下的功能链路 A/B/A；不将未安装的 comm limiter 扩展为可遥控能力。通信支路另用真实地面站和 `comm_data.downlink.set` 做负载卸载/恢复。


## 热控加热器—PDU 支路—实际热输入验收（2026-12-11）

- 扩展 `test_thermal_heater_commands_change_native_model_and_report_actual_telemetry`，在明确配置电池加热器功率与设定温度的原生工况下，分别检查待机基线、强制开启、功率参数调整和关闭。
- 正常基线要求 `eps.branch.heater_power_w=0`；加热开启时要求 `eps.loads.heater_power_w`、实际 PDU PowerNode 支路 `eps.branch.heater_power_w` 和 `thermal.battery.heater_heat_w` 均为正；调整到 6 W 后要求支路实际功率为 6 W 且实际热输入为正；关闭后要求实际支路功率和电池加热输入归零。
- 该测试建立电气支路功率与热节点实际输入的原生测量对应关系；它尚未以长时间热惯性响应证明电池温度变化幅度，温度动态趋势仍作为后续专门验收项。

## 通信测试时间轴修复（2026-12-11）

- `test_transmitter_rf_power_changes_both_station_paths_and_bus_load` 已扩展通信卸载/恢复阶段，原有最后一个 transmitter-off 采样仍使用 4.0 s，早于 4.5 s 的恢复采样，导致 `advance_to` 拒绝非递增时间。
- 已将最后采样改为 5.0 s，保持 `_config(7.0)` 时长范围内的严格递增仿真时间；未改变通信模型或放宽时间校验。

- 为避免基线温控器自动状态不确定，测试显式设置 `battery_heater_control_mode=off` 和 `heater_initial_on=False`，然后再通过原生命令开启；基线零功率断言因此具有确定前置条件。


## 热控长时温度响应配对实验（2026-12-11）

- 新增 `test_r13_battery_heater_has_measurable_long_horizon_temperature_response`：使用两次独立但完全相同的原生整星配置，固定 mission mode、初始 SOC、初始电池温度、热控参数、积分步长和采样周期；对照组保持加热器关闭，实验组通过正常遥控命令开启加热器。
- 两组均从 0.5 s 基线推进至 600 s，读取原生 `thermal.battery_temp_k`、`eps.branch.heater_power_w` 和 `thermal.battery.heater_heat_w`；实验组另对 0.5 s 原生遥测采样上的实际沉积热功率积分。
- 验收要求：两组起始温度一致；对照组加热支路与热输入保持零；实验组有正的实际电功率和热输入、累计沉积热量超过 5 kJ，且 600 s 电池温度高于匹配对照组至少 0.25 K。
- 该设计把“加热器命令/瞬时功率存在”提升为“实际热输入在长时间尺度上改变原生热节点温度”的配对证据。它仍是当前工程热模型的仿真验证，不构成在轨热控性能验证或真实卫星温度标定。
- 新测试已提交，须以该提交对应的 Native Whole-spacecraft CI 结果判断是否通过；不提前宣称温度响应验收完成。


### 长时温度配对实验的控制模式固定（2026-12-11）

- 首轮 Native CI 发现：仅在初始配置中写入 `battery_heater_control_mode=off`，不足以保证 600 s 全程 OFF；自动温控器在电池温度越过下限阈值后会重新开启加热器。
- 测试已改为两组在相同 0.5 s 基线之后，分别通过 `thermal.heater.control.set` 正常遥控命令明确设置 OFF 或 ON，再进入长时积分窗口。
- 该修正固定的是实验控制边界，不更改自动温控算法、热模型参数或物理验收阈值。修正后的提交仍须重新通过 Native Whole-spacecraft 回归。


## R1.3 第二十五轮：原始历史回放时钟对齐（2026-12-11）

- 回放逐帧调度不再以“上一次回调执行完成时刻 + 本帧间隔”累积定时器延迟，而是以回放起始墙钟锚点和每帧原始 `sim_time_s` 计算目标呈现时刻，避免浏览器调度/渲染耗时逐帧累积成时间漂移。
- 回放保持 1× 仿真时间比例；不插值、不补帧、不跨缺失原始样本合成状态。若回放帧的仿真时间非有限或不严格递增，则停止并给出明确错误。
- 持久化历史窗口服务增加窗口内 sequence 与 `sim_time_s` 严格递增校验；原始序号允许因其他遥测流穿插而有间隔，不要求相邻帧 sequence 连号。
- 新增回归覆盖仿真时间倒退和序号重复；原始帧时间戳/序号异常时 fail-closed。
- 当前改动提交：回放调度 `e9bd409935b397b226ced83f69bb7ab3101ba7bf`；历史时间合同 `d6ba99e5b5fd19c1326874254e9541aa8eed6212`；异常时间轴测试 `5ad03678fd8443c1b1ad32f6bdd8bec4d2869885`。待最新 head 的 Unit、Browser、Native 回归验证。


## R1.3 冻结收尾执行记录（2026-12-11）

### 范围冻结
- R1.3 不再新增设备类型、分系统模型、工作台配置项或仿真内核功能。
- 仅允许修改：跨分系统综合验收、归档回放 E2E、上述专项暴露的必要缺陷、验收报告。
- 不提前合并 main、不创建 Release。

### 专项 A：同一原生整星会话综合 A/B/A
- 新增 `test_r13_whole_spacecraft_cross_subsystem_power_data_thermal_ab_a`，在一个 `UnifiedPersistentRuntime` 中对 ADCS、载荷、通信和热控建立正常基线，联合卸载后读取真实支路功率、载荷活动/数据生成、通信 RF/下传速率和热控热输入，再联合恢复并与同会话基线比较。
- 所有效果断言读取原生遥测；命令 ACK 不作为物理效果证据。
- 首轮 CI 结果待定；若参数或运行时行为与预期不符，按实际模型修正测试工况，不放宽物理断言。

### 专项 B：归档回放 Chromium 时间精度与暂停/恢复
- 扩展 `tests/test_p9f_native_browser.py`：选取真实归档三维场景和原始帧，在真实 Chromium 中测量相邻仿真时间间隔与墙钟播放间隔。
- 验证暂停期间帧索引保持不变，恢复后从暂停帧继续按原始仿真时间推进。
- 采用有界时间容差以吸收 CI 调度抖动；不允许通过插值、补帧或改写原始时间戳满足断言。
- 浏览器专项需以该测试实际执行并通过为准，通用 Browser Smoke PASS 不能替代此专项证据。

### 收尾判据
- 专项 A 与专项 B 分别 PASS。
- 专项改动对应的 Static、Unit、Chromium、Native Whole-spacecraft 与 Independent Native Physical Acceptance 全部 PASS。
- 更新 PR 的历史状态描述和最终验收摘要；之后再转 Ready、合并 main、创建 Release。


## R1.3 专项 B 第四轮：跨分系统归档场景流合并（2026-12-11 10:55 UTC）

### 根因
- 真实浏览器 E2E 已确认 scene 快捷入口创建的整星会话具有独立的 whole.orbit 轨道/姿态遥测，以及来自其他分系统的链路遥测。
- 原归档场景选择器要求 archiveSceneBatches 中的全部字段必须同时存在于单一 catalog stream。该假设不成立，导致 scene option 不出现，真实回放 transport 无法显示。
- 这是产品归档读取逻辑的缺陷，不应只通过测试跳过场景回放来关闭专项。

### 修复
- scene 选项现在按每个字段批次从 telemetry catalog 中分别寻找来源 stream，并按 stream_id 合并请求计划。
- 归档加载时分别读取原生分系统 stream，只按完全相同的原始 sim_time_s 样本合并；不插值、不补帧、不伪造时间戳。
- 多流合并仅保留各来源流均存在的原始时间点，若无共同原始样本则明确报错。
- 回放显示仍以 whole.orbit 作为场景主流，保留原始 sequence 和仿真时间，其他分系统数据只补充对应原始帧 values。
- 修复提交：8688900be44a3f06b6a7717320e16cff6a6381bc。

### 验收
- 原有真实 Chromium E2E 对 scene / scene_custom 入口仍要求 scene 选项，并测量 1× 播放、暂停冻结和恢复继续；本轮不再跳过。
- 最新提交的 Three-mode Browser E2E run 48768128479、Chromium Smoke run 48768128571、Native Whole-spacecraft run 48768128511、Independent Native Physical run 48768128585、Unit run 48768128536 正在执行；Static syntax run 48768128468 已 PASS。
- 专项 B 尚未判 PASS，须待真实浏览器证据完成后确认。


### 专项 B 第五轮：区分场景必需遥测与可选叠加层（2026-12-11 11:10 UTC）
- 下载并检查 Three-mode E2E 证据包 `p9l4-three-mode-native-browser-evidence.zip`（run 48768261161）。真实场景会话 catalog 明确显示：`whole.orbit` 提供轨道位置和四元数真值；`whole.fast` 提供 eclipse；该会话并未提供地面站位置字段。
- 因此上一轮跨流合并后 scene option 仍不出现的直接原因是场景契约把 eclipse 和地面站链路覆盖层也设成必需字段。对合法场景而言，核心回放只需要原生轨道位置与姿态真值；日照/地面链路是可选覆盖层。
- 已将场景必需字段收敛为 `archiveOrbitFields` 与 `attitudeQuaternion` 两组；各自可从 catalog 的不同 stream 获取并按原始仿真时间合并。eclipse 和地面链路字段缺失时不阻止场景回放，现有渲染逻辑将其作为可选覆盖层处理。
- 未降低核心场景证据要求：轨道位置、姿态四元数、原始帧和仿真时间仍为必需；无共同原始时间样本仍明确失败。
- 修复提交：`bb079a44166931a26b9925b15b955e1eb9f8a01f`。需重新执行真实 Chromium E2E，确认 scene option 出现并验证播放时钟。


### 专项 B 第六轮：归档 API 六字段请求上限（2026-12-11 11:55 UTC）
- 第五轮真实 Chromium 复测已使 scene option 出现并进入场景读取；新失败从“缺少 session_id”响应中暴露为归档 API 错误响应。
- 检查 `src/sat_sim/interactive/api.py` 确认：`telemetry-history` API 对每次请求严格限制最多 6 个字段（`HISTORY_INVALID_FIELDS`）。轨道位置 3 项与姿态四元数 4 项虽来自同一 `whole.orbit` 流，合并后一次请求包含 7 项，触发 422。
- 已修正为按每个源流将字段再次切分成不超过 6 项的请求批次，然后按完全相同的原始仿真时间合并各响应；不插值、不补帧，且保持 API 原有字段上限。
- 真实 Chromium E2E 增加失败响应诊断（HTTP 状态、URL、JSON body），避免将 API 错误误报为缺少响应字段。
- 修复提交：`12757ebe223bed88b8c7cdcea3271f208f04fd26`；诊断测试提交：`882aa0b07ff7085e0d4d86f68d6a59a40598aa63`。
- 最新提交需重新运行真实 Three-mode E2E 与完整 CI；专项 B 仍未 PASS。


## R1.3 专项 B 最终验收结果（2026-12-11 13:20 UTC）

### 真实 Chromium / Basilisk 证据
- Workflow：P9-L4 three simulation mode user journeys，run `48790289718`，最终 SUCCESS；genuine-basilisk-three-mode-browser 与 guided-entry-and-dialog 两个 job 均 SUCCESS。
- Artifact：`p9l4-three-mode-native-browser-evidence`，artifact id `16525284893`；已下载并检查 `scene_custom-bounded/report.json` 与 `scene_custom-continuous/report.json`。
- 两个场景会话均为 `status=PASS`，Basilisk `2.11.0`，`telemetry_injection=false`，`page_errors=[]`、`console_errors=[]`、`request_failures=[]`。
- Bounded：whole.orbit 原始归档 41 帧，最后序号 40、仿真时间 20.0 s；首个 0.5 s 仿真间隔的墙钟耗时 0.561149344 s（比值 1.1223）；恢复后下一个 0.5 s 仿真间隔耗时 0.564833679 s（比值 1.1297）；暂停冻结帧索引为 1。
- Continuous：whole.orbit 原始归档 24 帧，最后序号 23、仿真时间 11.5 s；首个 0.5 s 仿真间隔的墙钟耗时 0.572887043 s（比值 1.1458）；恢复后下一个 0.5 s 仿真间隔耗时 0.575078937 s（比值 1.1502）；暂停冻结帧索引为 1。
- 两个模式均通过 1× 时间误差门槛（当前 E2E 接受范围为仿真间隔的 0.5–2.5 倍墙钟时间）；播放与恢复均推进到下一原始帧，暂停期间索引保持不变。
- 场景历史 API 返回 HTTP 200、`exact_original_samples=true`、`interpolated=false`、`decimated=false`；轨道位置和姿态字段来自 whole.orbit，按 API 每请求最多 6 字段分批读取后合并。未注入遥测、未插值、未补帧。

### 最新 head 完整 CI
- Static Checks：run `48790289927` PASS。
- Unit Tests：run `48790289747` PASS。
- Chromium Control-plane Smoke：run `48790289730` PASS。
- Genuine Three-mode Browser E2E：run `48790289718` PASS。
- Native Whole-spacecraft：run `48790289710` PASS。
- Independent Native Physical / Run Bundle：run `48790289945` PASS。
- 其余关联门禁（P9-C、P9-D、P9-E、P9-G、P9-H、P9-I、P9-M4、single-run creator、agent input consistency、responsive layout）均 PASS。

### 最终结论
- 专项 A（整星综合 A/B/A）已通过并关闭。
- 专项 B（归档场景回放时间轴）已通过并关闭。
- R1.3 技术验收门槛满足，可以进入发布收尾：PR 转 Ready、合并 main、创建正式 Release 并上传产品资产及 SHA-256。
- 该结论基于本节列明的 GitHub Actions 和归档报告；不代表真实航天器在轨标定或飞行验证。
