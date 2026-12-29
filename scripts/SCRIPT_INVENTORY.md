# SCRIPT_INVENTORY

版本：0.7.8

本清单是第一阶段模块自查和第二阶段交叉检查的结果。所有在用非生产脚本均位于根目录 `scripts/`；`src/` 只保留生产模块和正式 CLI，`tests/` 只保留自动化测试。

| 脚本 | 类别 | 状态 | 处理结论 |
|---|---|---|---|
| `calibrate_v5_opportunities.py` | V5 强化学习 | active | 用途为校准观测窗口的可靠性估计。参数包括高优先级观测尝试记录与结果路径。输出为分组校准误差对比。 |
| `compare_v5_cmg.py` | V5 强化学习 | active | 用途为对照相同姿态机动中的执行机构表现。参数包括两组归档、训练目录和策略名称。输出为逐次机动对比表。 |
| `diagnose_v5_delivery.py` | V5 强化学习 | active | 用途为追查多星任务未完整交付的环节。参数包括归档目录、样本分组与观测尝试路径。输出为交付诊断和观测尝试明细。 |
| `evaluate_v5_intent.py` | V5 强化学习 | active | 用途为复算保留任务意图对协同调度的影响。参数包括归档目录、独立样本清单与复算选项。输出为消融统计和样本示例。 |
| `replay_v5_autonomy_controls.py` | V5 强化学习 | active | 用途为分离冻结策略中控制环节对结果的影响。参数包括策略归档和任务输入复验选项。输出为逐组复算对照表。 |
| `replay_v5_hierarchy_checks.py` | V5 强化学习 | active | 用途为独立复评整星分层控制的补充样本。参数包括归档目录、样本组与输出目录。输出为逐项检查结果和汇总表。 |
| `replay_v5_joint_effects.py` | V5 强化学习 | active | 用途为分离整星协同策略中两个学习决策的贡献。参数包括冻结模型归档和样本索引。输出为独立复评的配对差异表。 |
| `replay_v5_joint_training.py` | V5 强化学习 | active | 用途为复现整星协同训练的 PPO 更新。参数包括训练归档路径。输出为模型更新一致性检查结果。 |
| `replay_v5_switching_omissions.py` | V5 强化学习 | active | 用途为检验省去同一目标下单次往返切换的效果。参数包括动态切换归档、复算目录与检查时段。输出为切换前后轨迹核对结果和差异表。 |
| `validate_v5_attitude.py` | V5 强化学习 | active | 用途为独立核对惯性指向控制和姿态轨迹。参数包括姿态归档与可选结果路径。输出为逐样本姿态和动作核对结果。 |
| `validate_v5_attitude_sensitivity.py` | V5 强化学习 | active | 用途为复核冻结姿控策略的积分步长和固定反馈敏感性。参数包括策略归档与结果路径。输出为多组步长及反馈对比。 |
| `validate_v5_autonomy.py` | V5 强化学习 | active | 用途为从原始帧复算 RL-A 至 RL-F 的训练与复评结果。参数包括归档文件或清单、训练目录与分组选项。输出为策略核验结果、样本表和归档索引。 |
| `validate_v5_autonomy_history.py` | V5 强化学习 | active | 用途为把飞轮功耗实验与早期四策略实验配对。参数包括归档根目录和历史实验清单。输出为同工况控制结果对比表。 |
| `validate_v5_autonomy_stability.py` | V5 强化学习 | active | 用途为诊断整星策略训练后的动作与收益稳定性。参数包括策略归档和抽样或均值复评选项。输出为逐例稳定性检查结果。 |
| `validate_v5_cmg_conservation.py` | V5 强化学习 | active | 用途为复算控制力矩陀螺机动的数值误差。参数包括归档、积分子步和电机做功检查选项。输出为动量与能量一致性统计。 |
| `validate_v5_cmg_sweep.py` | V5 强化学习 | active | 用途为核对不同机动角度的单轴配对实验。参数包括角度扫描归档、训练目录和基准样本。输出为交接及制动差异表。 |
| `validate_v5_credit.py` | V5 强化学习 | active | 用途为对照延迟奖励归因对下传策略的影响。参数包括训练归档、复评目录与结果路径。输出为独立对照轨迹和配对结果。 |
| `validate_v5_distributed.py` | V5 强化学习 | active | 用途为核对分布式策略对共享接收资源的使用。参数包括样本表及可选的归档与动作清单。输出为配对统计和动作一致性结论。 |
| `validate_v5_energy.py` | V5 强化学习 | active | 用途为复算整星能源调度和日照几何。参数包括批量核验脚本传入的归档字段与运行配置。输出为能源、轨道事件和训练一致性校验结果。 |
| `validate_v5_energy_batch.py` | V5 强化学习 | active | 用途为按种子配对核验整星能源协同实验。参数包括归档根目录、样本索引及并行度。输出为训练和独立复评对照表。 |
| `validate_v5_energy_turn.py` | V5 强化学习 | active | 用途为核验对日回转预留、提前起转和飞轮限幅实验。参数包括归档根目录和各版实验索引。输出为回转阶段、观测窗口与耗电对照表。 |
| `validate_v5_feedback.py` | V5 强化学习 | active | 用途为检验过站剩余容量反馈对冻结策略的作用。参数包括样本表和归档目录。输出为反馈开关复算与配对统计。 |
| `validate_v5_hierarchy.py` | V5 强化学习 | active | 用途为独立核验整星分层控制器的模型来源与决策。参数包括调用方传入的模型权重、状态与动作记录。输出为分层决策和控制量校验结果。 |
| `validate_v5_hierarchy_batch.py` | V5 强化学习 | active | 用途为配对核验整星分层试验及独立样本。参数包括归档目录、基准清单和复评索引。输出为试验样本与分组统计。 |
| `validate_v5_joint.py` | V5 强化学习 | active | 用途为根据全频遥测重建整星协同训练。参数包括批量核验传入的训练归档和策略记录。输出为耗电、任务表现与训练一致性结果。 |
| `validate_v5_joint_batch.py` | V5 强化学习 | active | 用途为核对整星协同训练及四策略复评。参数包括归档根目录和复评索引。输出为训练核验和逐例配对差异表。 |
| `validate_v5_momentum.py` | V5 强化学习 | active | 用途为核对连续机动中的动量管理和控制授权。参数包括姿态归档、训练目录和严格检查选项。输出为逐次运行和分段核验结果。 |
| `validate_v5_momentum_dynamics.py` | V5 强化学习 | active | 用途为独立积分反作用轮、磁力矩器和控制力矩陀螺动力学。参数包括调用方提供的姿态、执行机构状态与控制指令。输出为积分参考状态和物理量核对结果。 |
| `validate_v5_pressure.py` | V5 强化学习 | active | 用途为复核接收资源受限时的双星调度对照。参数包括分档测试表与可选的原始归档目录。输出为策略配对统计和动作核对结果。 |
| `validate_v5_priority.py` | V5 强化学习 | active | 用途为核查高价值任务的完整交付和策略执行。参数包括样本清单、归档目录和策略复算选项。输出为逐样本结果及策略配对表。 |
| `validate_v5_priority_stages.py` | V5 强化学习 | active | 用途为累计复算不同交付优先策略的影响。参数包括冻结工况清单、归档目录和窗口划分选项。输出为分阶段策略对照和轨迹检查结果。 |
| `validate_v5_robust_attitude.py` | V5 强化学习 | active | 用途为核验含噪声和外扰的鲁棒姿态控制。参数包括鲁棒姿控归档与可选结果路径。输出为逐样本测量、动力学和耗电核对结果。 |
| `validate_v5_service.py` | V5 强化学习 | active | 用途为独立核验下传授权和完整交付顺序。参数包括调用方提供的任务、过站与分包记录。输出为交付选择和首次过站检查结果。 |
| `validate_v5_solver.py` | V5 强化学习 | active | 用途为从遥测核对资源约束下的优化求解基准。参数包括工况清单、归档目录与汇总选项。输出为逐模型收益及任务可交付性核验结果。 |
| `validate_v5_switching.py` | V5 强化学习 | active | 用途为配对比较执行机构切换策略。参数包括复评归档、训练目录与结果路径。输出为交接、调姿与用电差异统计。 |
| `validate_v5_switching_benefit.py` | V5 强化学习 | active | 用途为将动态切换代价复评与固定代价实验逐帧配对。参数包括归档根目录和历史样本索引。输出为控制结果对比和切换事件明细。 |
| `validate_v5_switching_controls.py` | V5 强化学习 | active | 用途为冻结执行机构选择模型进行独立对照。参数包括已核验的切换归档和结果目录。输出为控制轨迹压缩包和对照表。 |
| `validate_v5_switching_history.py` | V5 强化学习 | active | 用途为对照三策略实验与历史执行机构选择轨迹。参数包括复评归档、历史清单和对照目录。输出为跨实验匹配与逐帧一致性结果。 |
| `audit_v4_geometry.py` | V4 编队 | active | 用途：Audit the D/E geometry replays independently of the controller. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `audit_v4_recapture.py` | V4 编队 | active | 用途为核查失形、捕获与燃料消耗。参数包括数据库、归档编号和证据目录。输出为 CSV 明细和汇总报告。 |
| `verify_v4_recapture_handover.py` | V4 编队 | active | 用途为验证延迟启用自主恢复。参数包括数据库、基准归档、输出目录和交接条件。输出为交接试验汇总与可选轨迹。 |
| `audit_v4_natural.py` | V4 编队 | active | 用途：Independent checks of the V4 natural flight archive, in SI units. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `audit_v4_pulses.py` | V4 编队 | active | 用途：Inspect V4 six-nozzle telemetry from a read-only formation archive. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `audit_v4_r0.py` | V4 编队 | active | 用途：Re-solve V4 E guidance from archived observations without changing flight code. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `audit_v4_r1.py` | V4 编队 | active | 用途：Replay individual E decisions against the R0 archive, not a continuous run. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `check_v4_rl1.py` | V4 编队 | active | 用途：Verify V4 precision-follow browser trial logs against raw SQLite streams. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `check_v4_rl2.py` | V4 编队 | active | 用途：Check sealed RL2, RL3 and MAPPO archives. Arguments: V4 radio directory, browser run list. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `audit_braking.py` | V4 编队 | active | 用途：Read-only check of V4 attitude runs. Pass DB and run IDs from 8024. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `audit_day.py` | V4 编队 | active | 用途：Usage: audit_day.py DB CSV RUN_ID [OTHER_RUN_ID ...]. Read-only frame checks. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `audit_mean.py` | V4 编队 | active | 用途：Check P1 archives. Pass SQLite path and two run IDs (meanOEFeedback, V4). 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `audit_pairs.py` | V4 编队 | active | 用途：Audit the V4 paired test from 8024, using the unmodified 500/501 km setup. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `audit_reconfig.py` | V4 编队 | active | 用途：Read-only V4 reconstruction check. Usage: audit_reconfig.py DB RUN_ID [CLOSED_ID]. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `audit_triangle.py` | V4 编队 | active | 用途：Read-only independent baseline reconstruction. Usage: audit_triangle.py DB RUN_ID. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `audit_tutorial.py` | V4 编队 | active | 用途：Replay the four P0 archives. Arguments: SQLite path and optional official .npz directory. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `check_reference.py` | V4 编队 | active | 用途：Independent seven-day J2 reference check at hourly boundaries. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `compare_joint.py` | V4 编队 | active | 用途：Compare historical excursions from two seven-day triangle runs. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `pulse_peaks.py` | V4 编队 | active | 用途：pulse peaks 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `radio_ablation.py` | V4 编队 | active | 用途：Summarize four matched audit_day runs per outage (o, p, g, b). 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `radio_guard_report.py` | V4 编队 | active | 用途：Compare matched seven-day outages using independently audited telemetry. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `radio_limits.py` | V4 编队 | active | 用途：Aggregate audit_day outputs for isolated radio sweeps around trial 22. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `radio_report.py` | V4 编队 | active | 用途：Summarize audit_day.py reports named 00..29, with .meta and .ok sidecars. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `reference_tutorial.py` | V4 编队 | active | 用途：Run with a local trusted AVSLab/basilisk v2.11.0 examples/BskSim path; plotting disabled. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `stress_report.py` | V4 编队 | active | 用途：stress report 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。 |
| `run_v4_lifetime.py` | V4 编队 | active | 用途：run v4 lifetime 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。 |
| `run_v4_link.py` | V4 编队 | active | 用途：V4 MAPPO continuation + eval. Args: initial archive, new manifest. Append D and E lifetime model IDs for a separate RL3 baseline batch. 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。 |
| `run_v4_mappo.py` | V4 编队 | active | 用途：Exercise MAPPO from V4. Pass an initial archive and a new output manifest. 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。 |
| `run_v4_rl1_browser.py` | V4 编队 | active | 用途：Create 25 local V4 archives. Pass an existing small V4 archive ID and a fresh manifest path. 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。 |
| `run_v4_rl2_browser.py` | V4 编队 | active | 用途：run v4 rl2 browser 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。 |
| `run_v4_rl3_browser.py` | V4 编队 | active | 用途：Usage: python scripts/run_v4_rl3_browser.py INITIAL_ARCHIVE NEW_MANIFEST. 参数：起始归档编号、清单路径及策略选项。输出：工作台运行记录和归档清单。 |
| `build.py` | Windows 简版工作台产品化 | active | 用途为构建 Windows x64 简版工作台。参数包括 --version、--output 和可选的 --v5-python。输出为运行包、源码包、离线教程和 SHA256SUMS.txt。 |
| `export_tutorial.py` | Windows 简版工作台产品化 | active | 用途为导出离线交互教程。参数 --output 指定文件路径。输出为内嵌样例、图像和脚本的 HTML 文件。 |
| `serve.py` | Windows 简版工作台产品化 | active | 用途：启动本机或指定私人 Wi-Fi 的简版工作台服务；参数：--port、--data-dir、--no-browser、--lan；输出：本机 URL、可选局域网 URL/一次性口令及运行数据目录。 |
| `read_windows_workbench_config.ps1` | 工作台配置和仿真核对 | active | 用途：解析 Windows 工作台的服务启动配置；参数：Root、HostName、Port；输出：运行目录、制品目录和交互服务开关。 |
| `verify_catalog_parameter_effects.py` | 工作台配置和仿真核对 | active | 用途：Run paired, one-parameter perturbations against satellite-browser model adapters.；参数：scope、output、--keys、--model、--backend、--sealed；输出：对照结果及指定的验证记录。 |
| `verify_cmg_mtb_inheritance.py` | 工作台配置和仿真核对 | active | 用途：Exercise browser edits, then compare sealed CMG and MTB replay curves.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_comm_page_inheritance.py` | 工作台配置和仿真核对 | active | 用途：Measure four installed radio components using browser drafts and sealed archive rows.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_component_page_inheritance.py` | 工作台配置和仿真核对 | active | 用途：Verify component-page edits against sealed standalone, ADCS and spacecraft replay rows.；参数：--port、--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_eps_thermal_inheritance.py` | 工作台配置和仿真核对 | active | 用途：Check physical changes from browser-edited equipment forms against sealed run telemetry.；参数：--chrome、--csv、--device；输出：对照结果及指定的验证记录。 |
| `verify_ground_station_component_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare single-page ground-station settings and installed replays.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_antenna_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare downlink antenna changes entered once on the component page.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_battery_limits_replay.py` | 工作台配置和仿真核对 | active | 用途：Exercise charging and discharging limits from the actual configuration pages.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_cmg_drive_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify individual CMG drive limits through both installed-model pages.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_css_fusion_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare numbered coarse Sun sensor fusion from the actual workbench forms.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_heater_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify heater wiring and thermal conversion from the actual workbench.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_imu_timing_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare configured IMU acquisition clocks with the delivered fusion input.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_link_margin_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Change each RF threshold in the workbench and compare native archive rows.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_magnetometer_readout_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify magnetometer readout limits, digitization and noise from workbench forms.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_modcod_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Prove fixed and adaptive MODCOD through the installed-model forms and archive.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_payload_sensor_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify payload sensor geometry and framing from the workbench to storage.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_payload_timing_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare actual workbench drafts and archived payload timing telemetry.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_pdu_branch_limits_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify PDU limits against archived battery and thermal responses.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_power_load_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify a component power profile on a real branch and in the battery balance.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_queue_packet_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare complete packet delivery using fixed lengths entered on the device page.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_queues_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Exercise native downlink queue accounting through both workbench configuration pages.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_radiator_surface_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify installed radiator controls using actual workbench configuration.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_star_exposure_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare configured star-tracker capture, output delay, and Sun exclusion.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_station_receivers_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify independent receiver changes at station 2 through both workbench forms.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_station_windows_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify scheduled station handover and storage balance through the workbench.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_stations_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify receiver selection and downlink on the two installed-model pages.；参数：--chrome、--csv、--partitions；输出：对照结果及指定的验证记录。 |
| `verify_installed_storage_full_policy_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare full-partition handling and downlinked data origin from workbench forms.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_storage_rate_limits_replay.py` | 工作台配置和仿真核对 | active | 用途：Exercise total storage rate limits from the component page and installed models.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_tank_reserve_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare a tank reserve set from the workbench across all model levels.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_thruster_transient_replay.py` | 工作台配置和仿真核对 | active | 用途：Edit thruster timing in the workbench and compare sealed thrust and fuel curves.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_installed_transmitter_startup_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare zero delay, delayed transmission and a missed contact on both forms.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_magnetic_bar_geometry_replay.py` | 工作台配置和仿真核对 | active | 用途：Check the three model levels with settings edited in the workbench.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_multi_queue_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare sealed telemetry from data-queue settings entered in the workbench.；参数：--chrome、--csv、--port；输出：对照结果及指定的验证记录。 |
| `verify_partition_limits_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify a single partition's limits with the adjacent partition left unchanged.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_pdu_recovery_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Compare independently changed PDU recovery settings across workbench levels.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_propulsion_page_inheritance.py` | 工作台配置和仿真核对 | active | 用途：Compare propulsion trials using validated drafts from all three browser pages.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_replay_curve_pairs.py` | 工作台配置和仿真核对 | active | 用途：Compare sealed physical telemetry at common timestamps for weak catalog witnesses.；参数：scope、--keys；输出：对照结果及指定的验证记录。 |
| `verify_sensor_inheritance.py` | 工作台配置和仿真核对 | active | 用途：Compare archived sensor measurements after editing hardware and numbered installations.；参数：--chrome、--csv、--port；输出：对照结果及指定的验证记录。 |
| `verify_storage_partitions_and_ground_stations.py` | 工作台配置和仿真核对 | active | 用途：Compare archived storage and ground-station runs entered on their actual workbench pages.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_thermal_network_routing_replay.py` | 工作台配置和仿真核对 | active | 用途：Exercise heat routing and bidirectional heat links using edited workbench forms.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `verify_transmitter_component_page_replay.py` | 工作台配置和仿真核对 | active | 用途：Verify transmitter settings from the single-device page and their installed inheritance.；参数：--chrome、--csv；输出：对照结果及指定的验证记录。 |
| `analyze_native_timing.py` | 既有节拍诊断分析 | active | 用途：只读关联漂移区间与实测调用耗时；参数：diagnostic_directory、--output、--threshold-ms（默认 200 ms）；输出：分析 JSON 与摘要，不改原始证据，不推断设备或 CPU 成因 |
| `audit_registry_plot_contract.py` | 数据集显式绘图契约核对 | active | 用途：核对注册表生成数据的已知提示格式和默认绘图约定；参数：--dataset-dir、--output（新路径）；输出：输入哈希、分割及逐记录报告和摘要，不改数据集，不声称模型准确率 |
| `diagnose_native_timing.py` | 独立进程原生节拍诊断 | active | 用途：复制应用并在自建进程运行诊断；参数：--output-dir、--wall-seconds（默认 60 s、至少 10 s）、--inject-fsync-delay-s（默认 0）；输出：副本、原始记录、日志与状态摘要，不接管既有耐久进程，不替代正式验收 |
| `preview_compact_workbench.py` | 独立紧凑工作台预览 | active | 用途：准备独立预览副本并按需启动本地服务；参数：--port（默认自动）、--prepare-only、--native-runtime、--dependency-dir；输出：预览副本、preview-state.json 和 URL，不修改生产源码或主环境 |
| `run_native_failure_recreation.py` | 原生异常与新建场景验收 | active | 只终止脚本自己新建的原生子进程，核验原始证据保留及新场景独立运行，不冒充断点续算 |
| `build_engineering_candidates.py` | CAD 工程对象候选映射 | active | 用途：将 workbench 设备类别与 CAD 装配节点建立保守候选关系；参数：--engineering-tree、--assembly-tree、--source-model、--source-revision、--output；输出：候选 JSON、命中依据及歧义/型号审查标记，不生成装机实例、空间锚点或 verified 映射 |\n| `export_workbench_engineering_tree.py` | P9-M2 工程对象树导出 | active | 用途：从正式 workbench catalog、scene catalog 和 capability schema 生成对象树；参数：--output；输出：workbench-object-tree.v2 JSON，仅导出设备类别/参量元数据，不创建装机实例或空间锚点 |\n| `extract_birds4_procedure_evidence.py` | P9-M3 装配程序证据提取 | active | 用途：校验固定 DOCX 的来源摘要并按原始顺序提取 OOXML 正文段落/表格；参数：--docx、--expected-size、--expected-git-blob-sha1、--source-commit、--output；输出：原始文本证据与来源收据，不自动解释装配关系或签发坐标 |\n| `fetch_birds4_unit_reports.py` | P9-M3 飞行单元测试报告获取 | active | 用途：从固定上游 commit 获取 Guarani-1、Maya-2、Tsuru 振动测试报告及 FM TVT 报告；参数：--manifest、--output-dir；输出：逐文件 Git blob SHA-1/SHA-256 校验收据，不把测试报告当作批准 BOM |\n| `extract_birds4_unit_reports.py` | P9-M3 飞行单元报告提取 | active | 用途：提取固定来源的飞行单元 VT/TVT 报告正文和表格定位；参数：--receipts、--output-dir；输出：按来源卫星和文档类型组织的原始文本索引，不签发 as-built 装配结论 |\n| `fetch_birds4_procedure.py` | P9-M3 固定装配程序获取 | active | 用途：从不可变上游 commit 获取 BIRDS-4 FM Assembly Procedure；参数：--manifest、--output；输出：经字节数和 Git blob SHA-1 校验的原始 DOCX，不修改源文件 |\n| `build_installation_review_packets.py` | P9-M3 实装证据审查包 | active | 用途：对 CAD 候选节点执行齐次矩阵/旋转正交性/父子变换一致性核验并生成证据缺口清单；参数：--candidate-mapping、--assembly-tree、--source-manifest、--procedure-extraction、--output；输出：CAD 源变换审查包，不生成实装变换、设备实例或空间锚点 |\n| `benchmark_iss_oem.py` | 外部轨道参考对照 | active | 离线核验 NASA OEM 哈希、坐标系与时间，比较真实原生轨道残差；不冒充飞行标定 |
| `check_sft_chunked_loss.py` | 微调损失等价验证 | active | 比较分块/完整损失及隐状态、输出头梯度，保留张量级证据 |
| `inspect_sft_data.py` | 微调序列审计 | active | 使用实际 tokenizer 检查长度与监督 token，不截断或静默丢弃样本 |
| `build_sft_dataset.py` | 微调数据构建 | active | 注册模板标签经 schema/compile 校验；按语义族隔离训练与验证，排除正式评测请求 |
| `train_modelscope_lora.py` | ModelScope GPU LoRA | active | 校验模型/数据摘要，使用 completion-only loss，保存 checkpoint/显存/损失证据 |
| `serve_modelscope_model.py` | 本机模型推理 | active | 校验基座和适配器摘要；仅 loopback 提供真实 GPU 推理，无模板替代 |
| `model_release.py` | 已训练模型分发与启动 | active | install/check/serve；核对发布包及固定基座哈希，安全解包并生成本机路径配置，支持已有制品离线安装；启动沿用现有CUDA服务，不反序列化训练参数 |
| `fetch_sft_model.py` | ModelScope 基座获取 | active | 只获取模型权重/配置/分词器，保存逐文件摘要，不执行远程模型代码 |
| `fetch_torch_wheel.py` | 微调 CUDA 环境 | active | 从官方索引解析确切 wheel，分段下载并核对官方 SHA-256 |
| `setup_uv.py` | uv 完整安装 | active | 安装固定依赖和官方校验 wheel；预取离线环境资产并运行严格 doctor |
| `fetch_environment_assets.py` | 轨道环境资产 | active | 从固定 NAIF/Basilisk 来源下载、校验并记录 SPICE、WMM2025 和 J2 资产；运行时不联网 |
| `fetch_ggm03s_gravity.py` | DT-1 高阶重力源数据 | active | 仅显式安装阶段获取 Basilisk v2.11.0 固定提交的完整 GGM03S 文件，严格核验 Git blob SHA-1、文件长度、完整阶次与来源 SHA-256，支持 --offline；不代替默认 J2-only、不下载运行时数据 |
| `fetch_igrf14_asset.py` | DT-1 地磁场系数 | active | 显式安装阶段从 IAGA V-MOD 固定提交读取 IGRF-14 2025 主场/2025-30 SV，核验 Git Blob 与源文件 SHA-256，确定性生成兼容 Basilisk 的 COF，支持 --offline；运行时不联网，不取代默认 WMM2025 |
| `fetch_space_weather_asset.py` | NRLMSISE-00 空间天气资产 | active | 用途：获取或离线验证 CelesTrak SW-Last5Years.csv；参数：--output、--url、--source-url、--refresh、--offline；输出：经过日期/数值校验的 CSV 和含 SHA-256、有效日期、明确或未知来源及检索时间的 manifest；运行时不联网 |
| `apply_basilisk211_battery_checkpoint.py` | Basilisk 原生 C++ 源码补丁 | active | 仅对确切 v2.11.0 提交进行版本锁定的 SimpleBattery C++ 状态导入/导出补丁；禁止更改 stock wheel 或宣称恢复验收 |\n| `inspect_continuous_recovery.py` | 持续仿真恢复证据审计 | active | 验证中断会话来源哈希、最后持久化遥测时刻并显式标注不支持原生物理状态无损续跑；只读检查 |
| `vendor_scene_assets.py` | 前端运行时资源准备 | active | 固定版本 Globe.gl、three-globe、Three.js 与 NASA Blue Marble 纹理离线打包；记录 npm 完整性、软件许可证及影像署名，不使用 CDN、不放宽 CSP |
| `archive_continuous_telemetry.py` | 持续遥测离线归档 | active | 对已结束会话执行压缩前后 SHA-256 校验的离线 gzip 归档、跨段完整性检查与显式失败恢复；不处理在线状态 |
| `audit_a4r_dc2_run_bundles.py` | A4R-DC2 evidence audit | active | Audits Composite Digital Twin Run Bundle adapter, legacy flags, manifests, and SHA-256 evidence |
| `audit_campaign_dataset.py` | Campaign 数据审计 | active | 校验数据集完整性、失败可见性和跨运行稳定输出 |
| `audit_r83m_native_archive.py` | R83m 原生物理归档独立核验 | active | 用途：只读检验固定 SHA 原始 ZIP、54×31 样本、27 组配对及 C++ 轮力矩读回；参数：archive、--report；输出：机器可读审计收据，原始归档不可变，不生成正式训练集 |
| `run_r84_native_imu_observability.py` | R84 原生 IMU/RW 研究执行 | active | 用途：运行 8 个唯一 Basilisk 原生工况及 1 次同种子回放；参数：--r83m-archive、--output-dir；输出：独立 IMU 观测、物理 QA、案例清单和哈希收据，不训练模型 |
| `run_r84r1_independent_noise_observability.py` | R84-R1 独立噪声可观测性研究 | active | 用途：运行 3,159 个唯一 Basilisk 原生工况及 1 次同 seed 回放；参数：--r83m-archive、--r0-artifact、--output-dir；输出：独立原始 IMU JSONL、健康误报控制、物理 QA、分布统计和哈希收据，不训练模型 |
| `run_r84r2_multipulse_multifeature_observability.py` | R84-R2 多脉冲多特征原生可观测性研究 | active | 用途：运行 2,862 个唯一 18 s Basilisk 原生工况及 1 次同 seed 回放；参数：--r83m-archive、--r84r1-artifact、--output-dir；输出：四脉冲原始 IMU JSONL、16 特征、健康误报控制、完整物理 QA 与哈希收据，不训练模型 |
| `audit_r84r2_raw_imu_feature_screen.py` | R84-R2-E0 原始 IMU 多特征探索审计 | active | 用途：对固定 SHA 的 R84-R1 原始 IMU artifact 做回溯式 8 维特征筛查；参数：--artifact、--report；输出：特征级和多特征健康控制/故障对照 JSON；不运行仿真、不训练模型、不作为独立确认 |
| `audit_interactive_baseline.py` | 交互扩展兼容基线 | active | 冻结测试计数、Doctor、release-check、OpenAPI 与脚本清单哈希 |
| `bootstrap_local.sh` | 环境初始化 | active | 保留并统一文件头与入口 |
| `bootstrap_windows.ps1` | 环境初始化 | active | 保留并统一文件头与入口 |
| `bsk_wheel_provenance.py` | Basilisk 发行件完整性审计 | active | 对固定官方 SHA-256、metadata-only satfix1 变更、Wheel RECORD、非法文件和伪造构建报告做安装前 fail-closed 校验；不声明依赖安全已清零 |
| `build_bsk_compat_wheels.py` | 依赖兼容构建 | active | 从已核验官方 BSK Wheel 仅重写依赖元数据并验证二进制载荷逐文件不变 |
| `build_dependency_security_gate.py` | 安全门禁 | active | 对完全未变化且不超过 72 小时的近期有效依赖审计执行可证明的限时继承，变化或过期时 fail-closed |
| `check_api_stack.ps1` | 环境诊断 | active | 保留并统一文件头与入口 |
| `check_basilisk_runtime.py` | Basilisk运行时检查 | active | 输出机器可读 Basilisk 安装、导入、版本与可用状态；正式数据门使用 fail-closed 结果。 |
| `check_engineering_verification_matrix.py` | 验证审计 | active | 保留并统一文件头与入口 |
| `check_experiment_center.py` | 功能审计 | active | 保留并统一文件头与入口 |
| `check_script_dependency_governance.py` | 工程治理 | active | 保留并统一文件头与入口 |
| `check_task_center.py` | 功能审计 | active | 保留并统一文件头与入口 |
| `check_workbench_reports_diagnostics.py` | 功能审计 | active | 保留并统一文件头与入口 |
| `clean_local_runtime_artifacts.py` | 本地洁净治理 | active | Ubuntu/Linux 入口；默认 dry-run，显式 `--apply` 后仅清理项目根目录内的缓存、运行目录、字节码及指定临时证据 |
| `diagnose_windows.ps1` | 环境诊断 | active | 保留并统一文件头与入口 |
| `export_native_vizard.py` | 官方 Basilisk Vizard 原生回放导出 | active | 仅本机有限时长原生整星；官方 vizInterface 生成不可覆盖的 .bin 与 SHA-256 清单；不是浏览器三维播放器或实时流 |
| `export_astrograph_diagnostic_mapping.py` | 诊断映射导出 | active | 导出故障机理、遥测特征和诊断 Pipeline 的受控互操作包 |
| `export_blender_display.py` | Blender 整星外观模型导出 | active | 用 Blender 5.2 从 satellite_inorbit.blend 的 SAT_root 导出展示用 GLB，供数字场景和变轨回放使用 |
| `generate_astrograph_rw_fault_dataset.py` | 数据集生成 | active | 生成反作用轮故障/名义配对数据和受控 sidecar 契约 |
| `generate_taskspec_schema.py` | 构建生成 | active | 保留并统一文件头与入口 |
| `generate_whole_spacecraft_adcs_eps_dataset.py` | 数据集生成 | active | 生成整星 ADCS/EPS 正常与单故障成对时序数据、清单和校准证据 |
| `ensure_basilisk_runtime.py` | Basilisk运行时引导 | active | 默认正式仿真前置：验证现有 bsk，或下载官方固定 Wheel、校验哈希、构建 metadata-only satfix1 后安装；不修改仿真二进制载荷。 |
| `fetch_official_bsk_and_build_offline_bundle.py` | 可选离线依赖构建 | active | 固定官方来源与哈希，生成 metadata-only satfix1；不作为默认运行时前置 |
| `install_offline_bsk.py` | 可选离线依赖安装 | active | 仅安装构建报告为 PASS 的平台匹配 Wheel |
| `install_windows.ps1` | 安装 | active | 保留并统一文件头与入口 |
| `repair_windows_environment.ps1` | 环境修复 | active | 保留并统一文件头与入口 |
| `review_astrograph_dataset_pair.py` | 数据治理 | active | 对技术门已通过的数据 Pair 记录具名审核 |
| `review_diagnostic_signature.py` | 诊断治理 | active | 冻结或拒绝精确诊断签名哈希 |
| `run_astrograph_basilisk_signal_gate.py` | 原生验收 | active | 执行 18 案例、9 配对 Basilisk 物理与诊断候选门 |
| `run_astrograph_roundtrip.py` | AstroGraph 验收 | active | 校验候选模型、知识图谱投影与融合闭环 |
| `run_basilisk_validation_suite.py` | 模型验证 | active | 保留并统一文件头与入口 |
| `run_capacity_benchmark.py` | 性能容量基准 | active | 以隔离子进程执行时长、采样、模型规模、并发和批量吞吐矩阵并生成正式容量证据 |
| `run_browser_e2e.py` | 浏览器测试 | active | 保留并统一文件头与入口 |
| `run_coupling_causality_suite.py` | 耦合因果验证 | active | 执行共享基线与单因素扰动的密封 Basilisk 配对试验并签发证据清单 |
| `run_coupling_completeness_gate.py` | 耦合治理 | active | 保留并统一文件头与入口 |
| `run_controlled_experience_acceptance.py` | 经验复用验收 | active | 以真实密封 Run Bundle 验证候选编译、评测、双人审批、快照、禁用、回滚、撤销、隔离和篡改拒绝 |
| `run_diagnostic_pipeline.py` | 诊断运行 | active | 执行受控诊断 Pipeline，并输出特征向量、候选证据图和交接记录 |
| `run_capability_integration_gate.py` | 能力一致性治理 | active | 校验基础模块映射与因果协议 |
| `run_engineering_verification_matrix.py` | 工程验证 | active | 保留并统一文件头与入口 |
| `run_experiment_browser_e2e.py` | 浏览器测试 | active | 保留并统一文件头与入口 |
| `run_experience_retrieval_benchmark.py` | 经验性能基准 | active | 测量 1k/10k/100k approved 经验索引检索 p50/p95、插入耗时和存储增长 |
| `run_experience_longitudinal_eval.py` | 经验纵向评测 | active | 执行真实 vLLM 无经验/批准经验配对 A/B、物理 Run Bundle 和 Token 符号检验 |
| `run_final_recovery_acceptance.py` | 恢复最终验收 | active | 串联六项能力严格遥测验收与逐文件全量回归 |
| `run_full_regression_supervised.py` | 全量回归监督 | active | 按文件隔离 pytest 并即时保存退出码和 JUnit |
| `run_interactive_performance_benchmark.py` | 交互软实时性能验收 | active | 实测 quantum、七档倍速、30 分钟漂移、指令/遥测延迟、并发 4、背压和 4 小时仿真长稳；CI 短测不外推正式 PASS |
| `run_interactive_assurance_acceptance.py` | 交互安全与可靠性验收 | active | 逐次执行认证、授权、注入、洪泛、篡改、竞态、恢复、确定性、资源释放和分段/批处理配对矩阵，保存 JUnit 与日志 |
| `run_reliability_acceptance.py` | 纵向可靠性验收 | active | 聚合纵向、容量与安全证据，并验证固定快照复现、经验隔离、vLLM/Worker 中断恢复和全对象确定性 |
| `run_six_internal_capability_acceptance.py` | 内部能力验收 | active | 六项 active/internal 能力逐项记录 Adapter、Legacy、运行时与遥测证据 |
| `run_segmented_runtime_feasibility.py` | 交互运行时验证 | active | 验证同一 Basilisk foundation 实例分段推进、增量采样和单段等价性 |
| `run_platform_acceptance.py` | 跨平台验收 | active | Ubuntu/Windows 通用入口，执行发布身份、严格 Doctor、严格 release-check、密封运行包及 vLLM 证据验收 |
| `build_r1_3_windows_portable.py` | R1.3 Windows x64 便携包构建 | active | 将锁定的 CPython 3.12/Basilisk 运行时、完整源码和离线场景资源打包为 EXE 启动器便携目录，生成 ZIP 与 SHA-256；CI 负责启动、健康检查及 R1.3 设备/回放资源冒烟验收 |
| `run_vllm_acceptance.py` | Agent验收 | active | 对 OpenAI-compatible vLLM 执行三项真实模型 TaskSpec、导出脚本、密封 Run Bundle 与物理验证验收 |
| `run_vllm_evidence_benchmark.py` | 模型性能基线 | active | 聚合真实模型调用证据并核验 vLLM 在线状态、GPU、延迟、Token、错误和重试预算 |
| `run_vllm_nl_e2e_matrix.py` | Agent全矩阵验收 | active | 分批执行31对象三模式及中英文/别名变体的真实vLLM端到端矩阵 |
| `run_vllm_nl_rejection_matrix.py` | Agent拒绝安全矩阵 | active | 在vLLM服务在线时验证歧义、未知、越权、过度声明和提示注入均于模型调用前结构化拒绝 |
| `sat-experience` (project CLI) | 经验库治理 | active | 从密封 Run Bundle 捕获轨迹，并管理检索、校验、候选 lesson、评测、双人审批、快照、禁用、回滚、备份和恢复 |
| `run_external_reference_alignment.py` | 外部参考仿真统计对照 | active | 只测量现有原生整星自有运行；保留配置、遥测与统计，不读取参考CSV、不拟造时序、不升级真实标定资格 |
| `run_reliability_soak.py` | 可靠性耐久 | active | 运行长生命周期 Worker 与周期回收的真实 TaskSpec 耐久矩阵，记录资源增长并支持断点续跑 |
| `run_rw_fault_scientific_closure.py` | RW 科学验证 | active | 执行配对数据可分性、规则基线和 ML 基准 |
| `run_task_center_browser_e2e.py` | 浏览器测试 | active | 保留并统一文件头与入口 |
| `run_ui_feature_playwright.py` | 浏览器测试 | active | 验证工作台关键 UI 交互、结果展示与导出流程 |
| `scan_dependencies.py` | 安全审计 | active | 保留并统一文件头与入口 |
| `start_local.sh` | 服务启动 | active | 保留并统一文件头与入口 |
| `start_local_windows.ps1` | 服务启动 | active | 保留并统一文件头与入口 |
| `start_windows.ps1` | 服务管理 | active | 保留并统一文件头与入口 |
| `status_windows.ps1` | 服务管理 | active | 保留并统一文件头与入口 |
| `stop_windows.ps1` | 服务管理 | active | 保留并统一文件头与入口 |
| `upgrade_windows.ps1` | 升级 | active | 保留并统一文件头与入口 |
| `validate_adcs_fault_injection_effects.py` | 故障注入验证 | active | 对每类 ADCS 故障生成成对样本并量化注入效应 |
| `validate_coupling_causality.py` | 耦合验证 | active | 基线—单因素扰动配对验证源变化、响应方向和时延 |
| `verify_dependency_remediation.py` | 安全修复核验 | active | 将历史联网漏洞基线与当前锁文件逐项比较，不替代新一轮联网扫描 |
| `verify_recovery_third_party.py` | 恢复依赖核验 | active | 默认校验强制 WMM/SPICE；Basilisk 采用运行时身份门禁，离线 Wheel 为可选增强 |
| `verify_source_package.py` | 发布审计 | active | 保留并统一文件头与入口 |
| `assess_rw_jam_readiness.py` | RW 准备度 | active | 基于合同、原生门和具名审批证据执行 fail-closed 准备度判定 |
| `audit_object_scenario_coverage.py` | 全对象覆盖治理 | active | 审计 31 个产品对象、候选场景、主能力、脚本导出与直接效果证据覆盖 |

| `evaluate_modelscope_taskspec.py` | AI 模型独立验收 | active | 真实服务生成、场景族隔离、语义检查与脚本执行；无标签回填 |
| `check_sft_attention.py` | 微调注意力核验 | active | CUDA BF16 注意力数值、梯度与因果性；不签发任务精度通过 |
| `run_native_browser_e2e.py` | 原生浏览器验收 | active | 真实 HTTP、Chromium、原生离线 Run 与实时会话控制；无物理协议桩 |
| `run_native_endurance.py` | 原生墙钟耐久试验 | active | 真实 Basilisk、连续墙钟及独立观测；24h 仅供人工评估，不自动批准恢复 |
| `audit_capability_output_surfaces.py` | 组件输出审计 | active | 真实注册执行链的默认工况输出与合同对照，不自动改合同或生成标签 |
| `convert_birds4_step.py` | BIRDS-4 CAD 参考资产转换 | active | 固定上游 commit 与 Git blob SHA-1，核验 STEP 来源、单位、装配树并导出米制 GLB；仅生成参考模型和证据，不认定 as-built 安装状态 |

## 交叉检查结论

- `tools/` 与 `scripts/` 的并列入口已合并，`tools/` 已删除。
- `start_local_windows.ps1` 为前台开发启动；`start_windows.ps1` 为后台运维启动，职责不同，不合并。
- `bootstrap_windows.ps1` 为源码开发环境初始化；`install_windows.ps1` 为正式安装入口，职责不同，不合并。
- 当前没有需保留的废弃脚本；`scripts/deprecated/` 仅保留治理说明。
- 新增脚本必须通过 `check_script_dependency_governance.py`。

## 第二阶段相似脚本交叉检查

| 脚本对 | 相似原因 | 是否合并 | 结论 |
|---|---|---:|---|
| `install_windows.ps1` / `repair_windows_environment.ps1` | 均调用 Windows 环境引导脚本 | 否 | 前者执行常规安装，后者强制重建损坏环境，操作语义和风险不同 |
| `run_browser_e2e.py` / `run_experiment_browser_e2e.py` | 共用 Playwright、TestClient 和静态资源装载逻辑 | 否 | 前者验证主工作台与诊断/日志，后者验证实验中心模板、参数扫描与对比，验收对象不同 |
| `start_local_windows.ps1` / `start_windows.ps1` | 均启动 Windows 服务 | 否 | 前者为前台开发启动，后者为后台运维启动 |
| `bootstrap_windows.ps1` / `install_windows.ps1` | 均涉及安装环境 | 否 | 前者是底层环境引导，后者是面向交付用户的正式安装入口 |

未发现内容完全重复的脚本；`scripts/deprecated/` 无可执行脚本，不存在已知僵尸代码。
| `build_parametric_synthetic_asset.FCMacro` | P9-M4-I 参数化几何基线 | active | 用途：在 FreeCAD 中按来源约束构造简化几何；输入：p9m4i-parametric-input.v1 JSON；输出：FCStd + STEP；缺少尺寸或位置来源即拒绝构建，不输出 GLB 或实装坐标 |
| `audit_synthetic_asset.py` | P9-M4-I AI 合成几何审计 | active | 用途：审计 synthetic reference GLB 的结构、网格、包围盒和来源摘要；参数：--manifest、--glb、--output；输出：仅限 synthetic_preview 的质量报告，不批准工程尺寸、安装坐标或 as-built 身份 |
| `run_triposr_g1.py` | P9-M4-I 许可门控图像到 3D | active | 用途：在许可明确的原始图像、固定 TripoSR commit/权重和显存预检通过后生成 G1 GLB；参数：--manifest、--output-dir、--preflight-only；输出：未注册的 GLB 候选与 provenance receipt，不分配物理尺度、安装坐标或 as-built 身份 |
| `fetch_p9m4i_source_image.py` | P9-M4-I NASA 来源采集 | active | 用途：从固定 NASA 媒体 URI 下载星敏 mock-up 并记录字节数、尺寸、来源与 SHA-256；参数：--output-dir、--receipt-only；输出：默认原始来源文件与 rights/intake receipt；公开 CI 使用 --receipt-only 仅写入元数据凭证，不上传原始图像，不执行预处理或模型推理 |
| `twin_sender.py` | V3 数字孪生 | active | 用途为向 V3 物理域发送记录并按确认进度续传。参数包括 endpoint、recording 和可选的 --ws。输出为发往服务端的遥测序列。 |
| `validate_v5_aeos.py` | V5 单星强化学习 | active | 用途为复现 BSK-RL 敏捷对地观测示例。无需命令行参数，输出两组仿真的状态、动作和奖励。 |
| `validate_twin_sensitivity.py` | V3 数字孪生 | active | 用途为只读核对 V3 蒙特卡洛敏感性。参数包括归档数据库、测试与训练评估编号和 --output。输出为 JSON 统计报告。 |
