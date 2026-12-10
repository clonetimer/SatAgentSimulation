"""R1.3 P1 telemetry-grounded device model integration contracts."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "sat_sim" / "web"


def test_device_model_renderer_loaded_before_live_scenes_and_packaged():
    html = (WEB / "workbench-v2.html").read_text(encoding="utf-8")
    build = (ROOT / "scripts/lite_workbench/build.py").read_text(encoding="utf-8")
    scenes = (WEB / "live-scenes.js").read_text(encoding="utf-8")
    assert html.index("live-device-models.js") < html.index("live-scenes.js")
    assert '"live-device-models.js"' in build
    assert "renderLiveDeviceModel(ctx,scene,v,phase)" in scenes


def test_model_fields_are_existing_telemetry_not_synthetic():
    source = (WEB / "live-scenes.js").read_text(encoding="utf-8")
    assert "adcs.cmg.body_torque_nm_" in source
    assert "adcs.cmg.gimbal_angle_rad_" in source
    assert "adcs.rw.speed_rad_s_" in source
    assert "eps.loads.payload_power_w" in source
    models = (WEB / "live-device-models.js").read_text(encoding="utf-8")
    assert "values.every(Number.isFinite)" in models
    assert "scene.name==='配电单元 · 载荷支路'" in models
    assert "phase" in models
    assert "setInterval" not in models
    assert "requestAnimationFrame" not in models


def test_canvas_models_use_actual_frame_values_in_browser():
    import os
    import pytest
    pw = pytest.importorskip("playwright.sync_api")
    executable = os.environ.get("SAT_SIM_BROWSER_EXECUTABLE")
    if not executable or not Path(executable).is_file():
        pytest.skip("Chromium executable unavailable")
    js = (WEB / "live-device-models.js").read_text(encoding="utf-8")
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable, headless=True, args=["--no-sandbox"])
        try:
            page = browser.new_page()
            page.set_content('<canvas id="model" width="640" height="240"></canvas>')
            page.add_script_tag(content=js)
            assert page.evaluate("""() => {
                const ctx=document.querySelector('canvas').getContext('2d');
                return renderLiveDeviceModel(ctx,{name:'CMG 1 · 框架角',kind:'gimbal'},[0.4],0)
                    && renderLiveDeviceModel(ctx,{name:'反作用轮 1',kind:'wheel'},[23.8],1.1)
                    && renderLiveDeviceModel(ctx,{name:'CMG 组 · 星体力矩',kind:'vector'},[1,2,3],0)
                    && renderLiveDeviceModel(ctx,{name:'配电单元 · 载荷支路',kind:'trend'},[38],0)
                    && !renderLiveDeviceModel(ctx,{name:'配电单元 · 载荷支路',kind:'trend'},[NaN],0)
                    && renderLiveDeviceModel(ctx,{name:'IMU · 本体系角速度',kind:'vector'},[0.01,-0.02,0.03,1],0)
                    && renderLiveDeviceModel(ctx,{name:'磁强计 · 本体系磁场',kind:'vector'},[0.00001,0.00002,-0.00003],0)
                    && renderLiveDeviceModel(ctx,{name:'太阳敏感器 · 本体系太阳方向',kind:'vector'},[0.5,0.4,0.7,1],0)
                    && !renderLiveDeviceModel(ctx,{name:'IMU · 本体系角速度',kind:'vector'},[0.01,0,0,0],0)
                    && !renderLiveDeviceModel(ctx,{name:'太阳敏感器 · 本体系太阳方向',kind:'vector'},[1,0,0,0],0)
                    && renderLiveDeviceModel(ctx,{name:'星敏感器 · 测量姿态',kind:'attitude'},[1,0,0,0,1],0)
                    && !renderLiveDeviceModel(ctx,{name:'星敏感器 · 测量姿态',kind:'attitude'},[1,0,0,0,0],0)
                    && !renderLiveDeviceModel(ctx,{name:'星敏感器 · 测量姿态',kind:'attitude'},[0,0,0,0,1],0)
                    && renderLiveDeviceModel(ctx,{name:'指向误差',kind:'angle'},[1.5],0)
                    && renderLiveDeviceModel(ctx,{name:'推进 · 模型启用状态',kind:'switch'},[0],0)
                    && renderLiveDeviceModel(ctx,{name:'推进 · 模型启用状态',kind:'switch'},[1],0)
                    && renderLiveDeviceModel(ctx,{name:'加热器 · 功率',kind:'trend'},[12],0)
                    && renderLiveDeviceModel(ctx,{name:'推力器组 · 星体系合力',kind:'vector'},[0.1,0.2,0.3],0)
                    && renderLiveDeviceModel(ctx,{name:'推力器组 · 星体系合力矩',kind:'vector'},[0.01,0.02,0.03],0)
                    && renderLiveDeviceModel(ctx,{name:'推力器 1 · 推力',kind:'trend'},[0.5],0)
                    && renderLiveDeviceModel(ctx,{name:'贮箱 · 剩余推进剂',kind:'trend'},[4.2],0);
            }""")
            evidence = Path(os.environ.get("SAT_SIM_EVIDENCE_DIR", str(Path.cwd() / "test-results")))
            evidence.mkdir(parents=True, exist_ok=True)
            samples = [
                ("cmg-gimbal", "CMG 1 · 框架角", "gimbal", [0.4], 0),
                ("reaction-wheel", "反作用轮 1", "wheel", [23.8], 1.1),
                ("cmg-torque", "CMG 组 · 星体力矩", "vector", [1,2,3], 0),
                ("pdu-power", "配电单元 · 载荷支路", "trend", [38], 0),
                ("imu", "IMU · 本体系角速度", "vector", [0.01,-0.02,0.03,1], 0),
                ("magnetometer", "磁强计 · 本体系磁场", "vector", [0.00001,0.00002,-0.00003], 0),
                ("sun-sensor", "太阳敏感器 · 本体系太阳方向", "vector", [0.5,0.4,0.7,1], 0),
                ("star-tracker", "星敏感器 · 测量姿态", "attitude", [1,0,0,0,1], 0),
                ("pointing-error", "指向误差", "angle", [1.5], 0),
                ("propulsion-enabled", "推进 · 模型启用状态", "switch", [1], 0),
                ("heater-power", "加热器 · 功率", "trend", [12], 0),
                ("thruster-force", "推力器组 · 星体系合力", "vector", [0.1,0.2,0.3], 0),
                ("thruster-torque", "推力器组 · 星体系合力矩", "vector", [0.01,0.02,0.03], 0),
                ("thruster", "推力器 1 · 推力", "trend", [0.5], 0),
                ("propellant-tank", "贮箱 · 剩余推进剂", "trend", [4.2], 0),
            ]
            for name, title, kind, values, phase in samples:
                assert page.evaluate("""([title,kind,values,phase]) => {
                    const ctx=document.querySelector('canvas').getContext('2d');
                    return renderLiveDeviceModel(ctx,{name:title,kind},values,phase);
                }""", [title,kind,values,phase])
                page.locator("#model").screenshot(path=str(evidence / f"r1.3-{name}.png"))
        finally:
            browser.close()
