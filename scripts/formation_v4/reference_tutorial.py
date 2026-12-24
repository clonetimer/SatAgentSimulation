# 用途：Run with a local trusted AVSLab/basilisk v2.11.0 examples/BskSim path; plotting disabled. 参数：按脚本说明提供仿真数据或参考路径。输出：编队验证结果。
"""Run with a local trusted AVSLab/basilisk v2.11.0 examples/BskSim path; plotting disabled."""

import sys
import types
import numpy as np
from pathlib import Path

root = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(root / key) for key in ("", "scenarios", "models")]
from Basilisk.utilities import vizSupport  # noqa: E402

vizSupport.vizFound = False
sys.modules["BSK_Plotting"] = types.ModuleType("BSK_Plotting")
from scenario_BasicOrbitFormation import scenario_BasicOrbitFormation  # noqa: E402
from scenario_RelativePointingFormation import scenario_RelativePointingFormation  # noqa: E402

for name, cls, mode in [
    ("basic", scenario_BasicOrbitFormation, "inertial3D"),
    ("pointing", scenario_RelativePointingFormation, "spacecraftPointing"),
]:
    s = cls()
    s.SetProgressBar(False)
    recs = []
    for i in (0, 1):
        sc = [s.DynModels.scObject, s.DynModels.scObject2][i]
        rec = sc.scStateOutMsg.recorder()
        s.AddModelToTask([s.DynModels.taskName, s.DynModels.taskName2][i], rec)
        recs.append(rec)
        if name == "pointing" and i == 0:
            continue
        c = (
            [s.FSWModels.cmdTorqueMsg, s.FSWModels.cmdTorque2Msg][i]
            if name == "basic"
            else s.FSWModels.cmdTorqueDirectMsg
        )
        tr = c.recorder()
        s.AddModelToTask(
            "mrpFeedbackTask"
            if name == "pointing"
            else ["mrpFeedbackRWsTask", "mrpFeedbackRWsTask2"][i],
            tr,
            -1,
        )
        recs.append(tr)
    s.InitializeSimulation()
    s.modeRequest = mode
    s.ConfigureStopTime(600000000000)
    s.ExecuteSimulation()
    out = {}
    for i, obj in enumerate(recs):
        print(name, i, len(obj.times()))
        for key in ["r_BN_N", "v_BN_N", "sigma_BN", "omega_BN_B", "torqueRequestBody"]:
            if hasattr(obj, key):
                out[str(i) + key] = getattr(obj, key)
    np.savez(Path(sys.argv[2]) / ("ref" + name), **out)
    del s
