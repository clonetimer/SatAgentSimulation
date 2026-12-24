# V4 和 Basilisk 编队示例的对应关系

V4 使用 Basilisk 的两套 spacecraft、共同调度器、extForceTorque 和反作用轮动力学。导航误差、相对运动控制、脉冲分配、能源保护和解编规划由本项目实现。P0 已接入 [BskSim 双星和相对指向](p0-tutorial.md)，P1 已接入 [平均根数反馈和等力矩限幅对照](p1-mean.md)。

[有限力矩下的制动限速与收敛验证](braking.md)

| 官方示例 | 在 V4 中的用途和边界 |
|---|---|
| [基础编队](https://avslab.github.io/basilisk/examples/scenarioFormationBasic.html) | 参考 Hill 系相对运动。长时域归档用官方 orbitalMotion.rv2hill 验证从星相对于主星的位置和旋转系速度。 |
| [双星结构](https://avslab.github.io/basilisk/examples/BskSim/scenarios/scenario_BasicOrbitFormation.html) | 对照双星状态、调度和记录。V4 保留独立的双星动力学实例。 |
| [平均根数反馈](https://avslab.github.io/basilisk/examples/scenarioFormationMeanOEFeedback.html) | 直接调用 meanOEFeedback。独立对比工况加入 J₂，自定义编队保留原二体模型。 |
| [相对轨道重构](https://avslab.github.io/basilisk/examples/scenarioFormationReconfig.html) | [已接入原生 spacecraftReconfig](reconfiguration.md)，V4 执行有限力矩调姿、指向许可和阀门事件积分。 |
| [交会](https://avslab.github.io/basilisk/examples/scenarioRendezVous.html) | 参考漂移、绕飞、驻留分阶段规划。不能把瞬时速度增量当作实际推力器输出。 |
| [相对指向](https://avslab.github.io/basilisk/examples/BskSim/scenarios/scenario_RelativePointingFormation.html) | 参考从星读取主星导航及视线指向。P0 官方相对指向工况已接入，自定义控制仍按推力和光照要求调姿。 |
| [差分阻力](https://avslab.github.io/basilisk/examples/scenarioDragRendezvous.html) | 需大气密度和姿态相关迎风面积，单独建模后再比较。 |
| [静电牵引](https://avslab.github.io/basilisk/examples/scenarioDebrisReorbitET.html) | 需要独立的静电力与带电体模型，不纳入现有装机回归。 |
| [Walker 星座](https://avslab.github.io/basilisk/examples/scenarioSatelliteConstellation.html) | 可参考轨道面和相位初始化，当前保持双星场景。 |
