# P0 双星教程复现

打开 [V4](http://127.0.0.1:8024/assets/workbench-v4.html)，配置仿真 → 仿真工况 → 官方双星，然后选择 Basilisk 姿态反馈或 V4 限速反馈。自定义编队继续使用原参数和控制路径。

## 复现口径

使用本地 Basilisk 2.11.0+satfix2，按 [AVSLab v2.11.0 BskSim](https://github.com/AVSLab/basilisk/tree/v2.11.0/examples/BskSim) 的两例初态运行。项目保留 ISC 许可的动力学和飞行软件模块，主类去掉路径注入和绘图基类。两种控制共用 750 kg 星体、[900,800,600] kg·m² 主惯量、导航、参考和执行机构。基础例两星用四轮金字塔，相对指向例主星未控、从星直接施加力矩。无轨道控制、地影限功率和故障。每次 600 s，步长 0.1 s，含初态 6001 帧。

V4 用现有速率环适配教程参考角速度和 MRP 姿态误差，保留 0.075 rad/s 和 0.06 N·m 限幅。它与官方反馈在增益和控制权限上均有差异。本结果不能分离控制律和限幅的影响。官方分支用原有增益与执行机构约束。基础例按三轴姿态的最短旋转角计误差，相对例按从星 [1,2,3] 方向与主星视线夹角计误差。

| 工况和回放 | 主星末误差 ° | 从星末误差 ° | 从星峰值指令 N·m | 从星峰值实际 N·m |
|---|---:|---:|---:|---:|
| [双星惯性 · 官方](http://127.0.0.1:8024/assets/workbench-v4.html#efd2f4e2dae54e7ea37e35b13f9f2b54) | 0.2284 | 0.0746 | 1.42145 | 0.48525 |
| [双星惯性 · V4](http://127.0.0.1:8024/assets/workbench-v4.html#b785d3589d744e01b8161d201bc082d3) | 102.6076 | 115.6221 | 0.06000 | 0.06000 |
| [相对指向 · 官方](http://127.0.0.1:8024/assets/workbench-v4.html#dd1ee780d77345e89ba7a2d2fd532169) | 未控 | 0.3006 | 3.04673 | 3.04673 |
| [相对指向 · V4](http://127.0.0.1:8024/assets/workbench-v4.html#d299c4f0a007477da15ed13c6697517f) | 未控 | 43.1429 | 0.06000 | 0.06000 |

同工况下两星惯性位置差为零。两算法 RTN 差最大 2.34×10⁻¹⁰ m 和 4.72×10⁻¹³ m/s。四次归档的 24004 帧均核对原生时钟、Hill 旋转系、姿态和执行机构。轮组力矩用前一帧指令按轮轴伪逆分配、逐轮限幅后重算，直接力矩与前一帧指令比较，最大差小于 8×10⁻¹⁶ N·m。

## 重查

独立运行官方脚本时仅禁用绘图与 Unity，另加末端记录器。官方脚本自带的部分记录器有未写入消息警告，比较使用原生航天器输出和控制任务末端力矩。两个官方分支的位置、速度、MRP、角速度和力矩指令逐帧与独立脚本一致。回放链接和下列校验依赖本机归档。

```powershell
.venv/Scripts/python.exe docs/engineering/formation-v4/reference_tutorial.py <本机官方源码的examples/BskSim目录> .tmp
.venv/Scripts/python.exe docs/engineering/formation-v4/audit_tutorial.py .tmp/v4-p0/state/formation_v4/formation.sqlite3 .tmp
```

[完整结果表](p0-results.csv)
