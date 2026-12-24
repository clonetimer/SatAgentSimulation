# V4 双星跟飞 RL1

多星编队 → 编队控制 → 强化学习 · 跟飞保持。选择策略及跟飞任务，训练完成后展开回放的强化学习分组，复制模型编号。再选加载模型独立评估，填入原训练归档编号并设置新初态。模型随本机训练归档保存，删除该归档会失去按编号加载的能力。独立评估保持权重不变。旧版评分仍可选。

PPO 采用线性高斯策略和线性价值函数，固定标准差 0.32，折扣 0.99，广义优势估计系数 0.95，裁剪范围 0.2，每轮更新 8 次。逐轴残差为 0.4 tanh(z)，乘以传统 RTN 对应轴反馈后加回原指令，再执行推力和燃料限制。单轴原指令为零时该轴无额外动作。安全距离 100 m 在策略外检查。

令 e 为位置误差模，v 为误差差分速度模，g 为单步耗油克数。每步奖励为

    (步长秒数 / 5) × [0.5 / (1 + e/E) + 0.5 × 同时达标指示量 − 0.2 × v/(V + v)] − C × g

精密任务 E=3 cm、V=1 mm/s、C=0.1。节油任务 E=30 cm、V=10 mm/s、C=0.5。跨任务得分不可直接比较。此次页面试验使用精密任务。各轮训练从相同初态开始，存储训练分数和最终模型，逐帧归档覆盖冻结策略的回放段。

## 复验

500 km、51.6°、J₂、目标间距 1 km、步长 5 s、时长 600 s。训练从星相位增加 0.00004°，各 8 轮。每组独立评估以训练种子加 1000 生成相位偏移，均匀采样 0.000025° 至 0.000055°，三种策略共享初态。300 至 600 s 共 61 帧须同时达标。下表误差为五组位置均方根误差的算术平均，耗油和奖励覆盖完整 600 s。

| 策略 | 达标 | 误差 mm | 耗油 g | 奖励 |
|---|---:|---:|---:|---:|
| 传统 | 5/5 | 1.763 | 8.027 | 81.068 |
| RL0 | 2/5 | 1163.199 | 6.670 | 25.725 |
| PPO | 5/5 | 1.757 | 8.022 | 81.337 |

复核已有归档可运行 `python scripts/check_v4_rl1.py .tmp/v4-p0/state/formation_v4/formation.sqlite3 docs/engineering/formation-rl1.jsonl`。重新生成整组试验可用 `python scripts/run_v4_rl1_browser.py 起始小型归档编号 新清单路径`。仅在本机 8024 服务和相应数据库存在时可用。

| 种子 | 策略 | 阶段 | 本机归档 |
|---|---|---|---|
| 17 | q | train | [f263d6b3f258427cafa90822e3462643](http://127.0.0.1:8024/assets/workbench-v4.html#f263d6b3f258427cafa90822e3462643) |
| 17 | ppo | train | [badd3076a5024f4cac8b9c078e7945f2](http://127.0.0.1:8024/assets/workbench-v4.html#badd3076a5024f4cac8b9c078e7945f2) |
| 17 | base | test | [0763dd0d28464c9a95124cbbf17f7342](http://127.0.0.1:8024/assets/workbench-v4.html#0763dd0d28464c9a95124cbbf17f7342) |
| 17 | q | test | [a598f54b83444719bfd1468e0fff5df7](http://127.0.0.1:8024/assets/workbench-v4.html#a598f54b83444719bfd1468e0fff5df7) |
| 17 | ppo | test | [53046a6306e7492fbb9a403820dec8c2](http://127.0.0.1:8024/assets/workbench-v4.html#53046a6306e7492fbb9a403820dec8c2) |
| 53 | q | train | [ff114f21f21c486891c6d615a6d382e0](http://127.0.0.1:8024/assets/workbench-v4.html#ff114f21f21c486891c6d615a6d382e0) |
| 53 | ppo | train | [6df6bcef2c2c471a87e1108cf76b9843](http://127.0.0.1:8024/assets/workbench-v4.html#6df6bcef2c2c471a87e1108cf76b9843) |
| 53 | base | test | [68ad0d27af8146f48278ad915af36a5f](http://127.0.0.1:8024/assets/workbench-v4.html#68ad0d27af8146f48278ad915af36a5f) |
| 53 | q | test | [68f9bd419b40417fb866f960dc3cc15d](http://127.0.0.1:8024/assets/workbench-v4.html#68f9bd419b40417fb866f960dc3cc15d) |
| 53 | ppo | test | [fa1259f993aa4bc68e75abec55970752](http://127.0.0.1:8024/assets/workbench-v4.html#fa1259f993aa4bc68e75abec55970752) |
| 91 | q | train | [966e3157889945138d0095069a5c8c24](http://127.0.0.1:8024/assets/workbench-v4.html#966e3157889945138d0095069a5c8c24) |
| 91 | ppo | train | [1d0ef90d857b40758576448cb2c47ff3](http://127.0.0.1:8024/assets/workbench-v4.html#1d0ef90d857b40758576448cb2c47ff3) |
| 91 | base | test | [a0237953fc73422aa1d0ba0ae8592c3b](http://127.0.0.1:8024/assets/workbench-v4.html#a0237953fc73422aa1d0ba0ae8592c3b) |
| 91 | q | test | [82ee2438a9594b0d903aa231d7869282](http://127.0.0.1:8024/assets/workbench-v4.html#82ee2438a9594b0d903aa231d7869282) |
| 91 | ppo | test | [c9e56a7967424846922c1fc7bccc2b5c](http://127.0.0.1:8024/assets/workbench-v4.html#c9e56a7967424846922c1fc7bccc2b5c) |
| 129 | q | train | [7ba45ca8d6f54c8a8f0c97df0d1d4a14](http://127.0.0.1:8024/assets/workbench-v4.html#7ba45ca8d6f54c8a8f0c97df0d1d4a14) |
| 129 | ppo | train | [6629716ec9b84337a7f36dcd041e794b](http://127.0.0.1:8024/assets/workbench-v4.html#6629716ec9b84337a7f36dcd041e794b) |
| 129 | base | test | [d3c41ae6dbe84a5896dbcf1eb5dcf9dd](http://127.0.0.1:8024/assets/workbench-v4.html#d3c41ae6dbe84a5896dbcf1eb5dcf9dd) |
| 129 | q | test | [565690fcc99a465c83ca7507befd6b20](http://127.0.0.1:8024/assets/workbench-v4.html#565690fcc99a465c83ca7507befd6b20) |
| 129 | ppo | test | [ab0084a67d1f40e6a04411132ac5a4eb](http://127.0.0.1:8024/assets/workbench-v4.html#ab0084a67d1f40e6a04411132ac5a4eb) |
| 173 | q | train | [7776b148274b4957afe3ce868758d90c](http://127.0.0.1:8024/assets/workbench-v4.html#7776b148274b4957afe3ce868758d90c) |
| 173 | ppo | train | [5044e503e4574059be3b8958e54a8273](http://127.0.0.1:8024/assets/workbench-v4.html#5044e503e4574059be3b8958e54a8273) |
| 173 | base | test | [1e5e08726a2a43a49fc93ef0ab194ea7](http://127.0.0.1:8024/assets/workbench-v4.html#1e5e08726a2a43a49fc93ef0ab194ea7) |
| 173 | q | test | [0ee52f43b59d4f84b54d3b5379d89d83](http://127.0.0.1:8024/assets/workbench-v4.html#0ee52f43b59d4f84b54d3b5379d89d83) |
| 173 | ppo | test | [49644e1b5b2c4da78ef4c5a0a51dd5d1](http://127.0.0.1:8024/assets/workbench-v4.html#49644e1b5b2c4da78ef4c5a0a51dd5d1) |
