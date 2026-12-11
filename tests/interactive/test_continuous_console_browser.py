"""Real Chromium interaction smoke test for the no-code continuous console.

Only the isolated browser/control-plane fixture uses a protocol double;
real Basilisk physics and TC/TM runs have independent native CI gates.
"""
from __future__ import annotations

import os
import json
import time
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from sat_sim.api import create_app


class UiProtocolDouble:
    def __init__(self, *, rw4=False):
        self.current_time_s = 0.
        self.commands = []
        self.rw4 = rw4
    def prepare(self):
        pass
    def apply_command(self, command):
        self.commands.append(command.operation)
    def advance_to(self, stop_time_s):
        self.current_time_s = stop_time_s
        values = {
            "time_s": stop_time_s,
            "orbit.radius_m": 7000000.,
            "adcs.pointing_error_deg": 0.12,
            "eps.battery_soc": None,  # Browser regression: absent TM is not 0% SOC.
        }
        # Protocol double solely for browser selection tests, not native physics.
        if self.rw4:
            values["adcs.rw.speed_rad_s_3"] = 77.
        return (values,)
    def audit_native_checkpoint_coverage(self):
        # UI-only test double. Actual Basilisk ownership is tested in native CI.
        from sat_sim.interactive.native_checkpoint_audit import create_coverage_report
        nanos = round(self.current_time_s * 1.e9)
        return create_coverage_report(
            sim_time_s=self.current_time_s,
            observations={"spacecraft": {"position_m": [7000000., 0., 0.]}},
            unavailable={},
            native_worker_ident=1,
            scheduler_phase={
                "current_nanos": nanos, "next_task_time_nanos": nanos+200000000,
                "until_next_task_nanos": 200000000,
                "native_clock_restore_proven": False,
                "task_queue_restore_proven": False,
                "event_queue_restore_proven": False,
            },
        )
    def read_delta(self):
        return ()
    def finalize(self):
        return {"summary": {"overall_status": "PASS"}}
    def abort(self):
        return None


def _navigation_snapshot(page, selector, label, tmp_path, records):
    proof = page.locator(selector).evaluate("""(node) => {
        const details=[]; for(let p=node.parentElement;p;p=p.parentElement) {
            if(p.tagName==='DETAILS') details.push({id:p.id,open:p.open,summary:p.querySelector(':scope > summary')?.textContent});
        }
        return {textContent:node.textContent,innerText:node.innerText,details,
            checkVisibility:typeof node.checkVisibility==='function' ? node.checkVisibility() : null};
    }""")
    proof.update(label=label, selector=selector, playwright_visible=page.locator(selector).is_visible())
    records.append(proof)
    (tmp_path / "r32-navigation-proof.json").write_text(json.dumps(records,ensure_ascii=False,indent=2),encoding="utf-8")
    return proof


def _reveal_with_keyboard(page, selector, label, tmp_path, records):
    """Follow real disclosure summaries; never set .open or force an action."""
    _navigation_snapshot(page, selector, label + "-before", tmp_path, records)
    for _ in range(10):
        closed = page.locator(selector).evaluate("""(node) => {
            const all=[...document.querySelectorAll('details')], found=[];
            for(let p=node.parentElement;p;p=p.parentElement) {
                if(p.tagName==='DETAILS' && !p.open) found.push({index:all.indexOf(p),id:p.id});
            }
            return found.reverse();
        }""")
        if not closed:
            break
        index = closed[0]["index"]
        summary = page.locator("details").nth(index).locator(":scope > summary")
        assert summary.is_visible()
        summary.focus()
        assert summary.evaluate("(node) => document.activeElement === node")
        summary.press("Enter")
        page.wait_for_function("(index) => document.querySelectorAll('details')[index].open", arg=index)
    visible = page.locator(selector).is_visible()
    if not visible:
        visibility = page.locator(selector).evaluate("""node => {
            const chain=[]; for(let p=node;p;p=p.parentElement) chain.push({
              tag:p.tagName,id:p.id,className:p.className,
              display:getComputedStyle(p).display,visibility:getComputedStyle(p).visibility,
              hidden:p.hidden,rect:(()=>{const r=p.getBoundingClientRect();return [r.width,r.height]})()
            });
            return chain;
        }""")
        raise AssertionError(f"{selector} remains hidden after disclosure: {visibility}")
    return _navigation_snapshot(page, selector, label + "-after", tmp_path, records)


def _wait_for_command_submission(page, key, count, page_errors):
    try:
        page.wait_for_function(
            "(expected) => Array.isArray(window[expected.key]) && window[expected.key].length === expected.count",
            arg={"key": key, "count": count},
            timeout=5000,
        )
    except Exception as error:
        diagnostic = page.evaluate("""() => {
            const dialog = document.querySelector('dialog.live-command-dialog');
            const form = dialog?.querySelector('form');
            const submit = form?.querySelector('button[type=submit]');
            const picker = form?.elements?.operation;
            const alert = form?.querySelector('[data-command-error]');
            return {
                dialogOpen: Boolean(dialog?.open),
                operation: picker?.value ?? null,
                submitDisabled: submit?.disabled ?? null,
                formValid: form?.checkValidity() ?? null,
                invalidFields: [...(form?.querySelectorAll(':invalid') ?? [])].map(node => ({
                    name: node.name, value: node.value, message: node.validationMessage,
                    hidden: node.offsetParent === null
                })),
                commandError: alert?.textContent ?? null,
                formHandler: typeof form?.onsubmit
            };
        }""")
        raise AssertionError(
            f"Command callback was not reached for {key}={count}; "
            f"diagnostic={json.dumps(diagnostic, ensure_ascii=False)}; "
            f"page_errors={page_errors}"
        ) from error


def test_chromium_creates_operates_and_stops_continuous_session(tmp_path, monkeypatch):
    playwright_module = pytest.importorskip("playwright.sync_api")
    monkeypatch.setenv("SAT_SIM_INTERACTIVE_ENABLED", "1")
    monkeypatch.delenv("SAT_SIM_SUPERVISED_NATIVE_RUNTIME", raising=False)
    running = []
    created_specs = []
    def factory(spec):
        assert spec.continuous
        assert spec.capability_id == "whole_spacecraft.unified_native.v1"
        created_specs.append(spec)
        rw4 = spec.task_spec["parameters"]["values"].get("rw_configuration") == "pyramid_4"
        runtime = UiProtocolDouble(rw4=rw4)
        running.append(runtime)
        return runtime, None
    monkeypatch.setattr("sat_sim.interactive.api.build_persistent_runtime", factory)
    app = create_app(
        artifacts_root=tmp_path / "artifacts", runs_root=tmp_path / "runs",
        embedded_worker=False, auth_mode="disabled",
    )
    with TestClient(app) as client, playwright_module.sync_playwright() as p:
        browser = p.chromium.launch(headless=True,
                                    executable_path=os.environ.get("SAT_SIM_BROWSER_EXECUTABLE"),
                                    args=["--no-sandbox", "--disable-dev-shm-usage"])
        try:
            page = browser.new_page(viewport={"width": 1600, "height": 1050},
                                    locale="zh-CN")
            failures = []
            navigation_records = []
            page.on("pageerror", lambda exc: failures.append(str(exc)))
            def route_request(route):
                request = route.request
                parsed = urlsplit(request.url)
                assert parsed.netloc == "workbench.test"
                path = parsed.path + (("?" + parsed.query) if parsed.query else "")
                response = client.request(
                    request.method, path,
                    content=request.post_data.encode("utf-8") if request.post_data else None,
                    headers={key: value for key, value in request.headers.items()
                             if key.lower() in ("authorization", "content-type", "accept")},
                )
                route.fulfill(
                    status=response.status_code,
                    body=response.content,
                    headers={key: value for key, value in response.headers.items()
                             if key.lower() in ("content-type", "cache-control")},
                )
            page.route("https://workbench.test/**", route_request)
            dialog_messages = []
            page.on("dialog", lambda dialog: (dialog_messages.append(dialog.message), dialog.accept()))
            page.goto("https://workbench.test/", wait_until="domcontentloaded")
            # Exercise the new default wizard's limited-realtime branch first.
            page.locator("#wizardView").wait_for(state="visible")
            page.get_by_role("button", name="运行正常仿真").click()
            page.get_by_role("button", name="整星").click()
            page.locator("#wizardOptions [data-wizard-object='whole_spacecraft']").click()
            page.locator("#wizardOptions [data-wizard-mode='limited_realtime']").wait_for(state="visible", timeout=20000)
            assert page.locator("#wizardOptions [data-wizard-mode='continuous_realtime']").count() == 1
            page.locator("#wizardOptions [data-wizard-mode='limited_realtime']").click()
            page.locator("#interactiveView").wait_for(state="visible", timeout=15000)
            assert page.locator("#interactiveCreateDetails").evaluate("(el) => el.open")
            assert page.locator("#wizardView").is_visible()
            assert page.locator("#interactiveView").evaluate("(node) => node.closest('#wizardView') !== null")
            page.locator("#interactiveWizardBackBtn").click()
            page.locator("#wizardOptions [data-wizard-mode='offline']").wait_for(state="visible")
            page.locator("#wizardOptions [data-wizard-mode='offline']").click()
            page.locator("#wizardConfigSections").wait_for(state="visible")
            # P2: the wizard exposes three disclosure levels without removing
            # or rebuilding the authoritative Schema-backed form.
            page.locator("#wizardParametersPanel > summary").click()
            form = page.locator("#wizardParameterHost #dynamicForm")
            form.wait_for(state="attached")
            registered_field_count = form.locator(".form-field").count()
            assert registered_field_count > 0
            page.locator('[data-wizard-parameter-mode="runtime"]').click()
            assert form.get_attribute("data-wizard-parameter-mode") == "runtime"
            assert not form.is_visible()
            assert form.locator(".form-field").count() == registered_field_count
            page.locator('#wizardParametersPanel button[data-wizard-parameter-mode="recommended"]').click()
            assert form.get_attribute("data-wizard-parameter-mode") == "recommended"
            assert form.is_visible()
            page.locator('#wizardParametersPanel button[data-wizard-parameter-mode="all"]').click()
            assert form.get_attribute("data-wizard-parameter-mode") == "all"
            assert page.locator('#wizardParametersPanel button[data-wizard-parameter-mode="all"]').get_attribute("aria-pressed") == "true"
            assert form.locator(".parameter-section[open]").count() > 0
            page.locator('#wizardParametersPanel button[data-wizard-parameter-mode="recommended"]').click()
            page.locator("#wizardParameterSearch").fill("orbit")
            assert form.locator(".form-field").count() > 0
            page.locator("#wizardParameterSearch").fill("")
            # P3: purpose-first observability keeps QoI and time-series separate,
            # and only exposes fields supplied by the selected capability schema.
            qoi_rows = page.locator("#wizardQoiChoices .wizard-qoi-row")
            curve_rows = page.locator("#wizardCurveChoices .wizard-curve-row")
            assert qoi_rows.count() > 0
            assert curve_rows.count() > 0
            assert page.locator("#wizardOutputPurposes [data-output-purpose='attitude']").count() == 1
            page.locator("#wizardOutputPurposes [data-output-purpose='attitude']").click()
            assert page.locator("#wizardOutputPurposes [data-output-purpose='attitude']").get_attribute("aria-pressed") == "true"
            assert page.locator("#wizardCurveChoices .wizard-curve-card").count() > 0
            technical_name = page.locator("#wizardCurveChoices .wizard-curve-technical code").first.evaluate("(node) => node.textContent")
            page.locator("#wizardOutputSearch").fill(technical_name)
            assert page.locator("#wizardCurveChoices .wizard-curve-technical code").count() == 1
            assert "匹配" in page.locator("#wizardOutputSearchCount").inner_text()
            page.locator("#wizardOutputSearch").fill("")
            page.locator("#wizardOutputPurposes [data-output-purpose='all']").click()
            page.locator("#wizardRestoreOutputDefaultsBtn").click()
            assert "恢复当前模型 Schema 提供的推荐输出组合" in page.locator("#wizardNotice").inner_text()
            assert page.locator("#wizardQoiChoices input:checked").count() > 0
            assert page.locator("#wizardCurveChoices .wizard-curve-row input:checked").count() > 0
            page.locator("#wizardBackBtn").click()
            page.locator("#wizardOptions [data-wizard-mode='offline']").wait_for(state="visible")
            # The default entry is now the rule-driven wizard; this regression
            # exercises the advanced realtime controls and explicitly enters
            # the retained engineering workbench before editing its form.
            page.locator("#wizardAdvancedBtn").click()
            # Edit the current offline whole-spacecraft form, then import the
            # same approved native value into each realtime UI. Browser test
            # checks only UI/API wiring; it never claims physical equivalence.
            page.locator("#singleRunGuide[data-stage='configure']").wait_for(timeout=30000)
            catalog_toggle = page.locator("#toggleMobileCatalogBtn")
            if catalog_toggle.get_attribute("aria-expanded") != "true":
                catalog_toggle.focus()
                catalog_toggle.press("Enter")
            page.locator("#capabilityList [data-object-id='whole_spacecraft']").click()
            offline_orbit = page.locator("#dynamicForm [data-path='parameters.values.orbit_radius_m']")
            offline_orbit.wait_for(state="attached", timeout=20000)
            offline_orbit.fill("7230000")
            offline_orbit.press("Tab")
            assert page.locator("#simulationModeChooser").is_visible()
            page.locator("#modeBoundedRealtimeBtn").click()
            page.locator("#interactiveView").wait_for(state="visible", timeout=15000)
            assert page.locator("#wizardView").is_visible()
            assert page.locator("#interactiveView").evaluate("(node) => node.closest('#wizardView') !== null")
            assert not page.locator("#interactiveContinuous").is_checked()
            assert "参数审核完成" in page.locator("#simulationModeChooserStatus").inner_text()
            page.locator("#interactiveOfflineConfigStatus").get_by_text("已导入并冻结当前离线参数修改快照", exact=False).wait_for(timeout=15000)
            assert "orbit_radius_m" in page.locator("#interactiveOfflineConfigStatus").inner_text()
            assert running == []  # Review must not auto-start a physical run.
            page.locator("#wizardRealtimeBackBtn").click()
            page.locator("#wizardAdvancedBtn").click()
            page.locator("#modeContinuousRealtimeBtn").click()
            page.locator("#continuousView").wait_for(state="visible", timeout=15000)
            assert page.locator("#continuousCreateDetails").evaluate("(el) => el.open")
            assert page.locator("#wizardView").is_visible()
            assert page.locator("#continuousView").evaluate("(node) => node.closest('#wizardView') !== null")
            assert "参数审核完成" in page.locator("#simulationModeChooserStatus").inner_text()
            page.locator("#continuousOfflineConfigStatus").get_by_text("已导入并冻结当前离线参数修改快照", exact=False).wait_for(timeout=15000)
            assert page.locator('[data-native-key="orbit_radius_m"]').input_value() == "7230000"
            assert running == []  # Import is configuration only.
            assert page.locator("#continuousView").is_visible()
            assert page.locator("#interactiveView").is_hidden()
            assert page.locator("#continuousNavButton").get_attribute("class").find("active") != -1
            assert page.locator("#continuousState").inner_text() == "未选择"
            catalog_count = len(client.get("/interactive/commands/catalog").json()["commands"])
            assert catalog_count >= 54
            page.get_by_text(f"已连接服务器遥控目录：{catalog_count} 类指令", exact=False).wait_for(timeout=15000)
            assert page.locator("#continuousOperation option").count() == catalog_count
            # A catalogue alone is insufficient without a selected session.
            assert page.locator("#continuousCommandSubmit").is_disabled()
            # The same backend command catalogue drives the continuous console.
            page.locator("#continuousOperation").select_option("eps.load.set")
            assert page.locator("#continuousCommandSubmit").is_disabled()
            assert page.locator("#continuousCatalogFields [data-command-field='load_id']").count() == 1
            assert page.locator("#continuousCatalogFields [data-command-field='enabled']").count() == 1
            assert "subsystem.eps" in page.locator("#continuousCommandHelp").inner_text()
            page.locator("#continuousOperation").select_option("comm_data.downlink.set")
            assert page.locator("#continuousCatalogFields [data-command-field='rate_bps']").count() == 1
            page.locator("#continuousOperation").select_option("comm_data.fault.inject")
            assert "fault_operator" in page.locator("#continuousCommandHelp").inner_text()
            page.locator("#continuousOperation").select_option("adcs.target.set")

            page.locator("#continuousSessionId").fill("browser-r7d")
            # Reviewed import intentionally expands the native form.\n            assert page.locator("details.continuous-native-config").evaluate("(el) => el.open")
            page.locator('[data-native-key="orbit_radius_m"]').fill("7200000")
            page.locator('[data-native-key="battery_capacity_wh"]').fill("210")
            page.locator('[data-native-key="initial_soc"]').fill("0.7")
            page.locator('[data-native-key="rw_configuration"]').select_option("pyramid_4")
            assert page.locator('[data-native-key="rw_initial_speed_rad_s_3"]').is_enabled()
            page.locator('[data-native-key="rw_initial_speed_rad_s_3"]').fill("125")
            page.locator('[data-native-key="rw_configuration"]').select_option("orthogonal_3")
            assert page.locator('[data-native-key="rw_initial_speed_rad_s_3"]').is_disabled()
            page.locator('[data-native-key="rw_initial_speed_rad_s_0"]').fill("-75")
            page.locator('[data-native-key="rw_max_torque_nm"]').fill("0.08")
            for axis, value in zip("xyz", ("-0.003", "0", "0.006")):
                page.locator(f'[data-native-key="initial_body_rate_{axis}_rad_s"]').fill(value)
            page.locator("#continuousQuantum").select_option("0.2")
            page.locator("#continuousPaced").check()
            page.locator("#continuousCreateForm button[type=submit]").click()
            page.wait_for_function(
                "() => document.querySelector('#continuousState').dataset.state === 'READY'",
                timeout=15000,
            )
            assert len(running) == 1
            assert page.locator("#continuousState").inner_text() == "准备就绪"
            assert page.locator("#continuousState").get_attribute("title") == "READY"
            assert not page.locator("#continuousCreateDetails").evaluate("(el) => el.open")
            assert not page.locator("#continuousEngineeringDetails").evaluate("(el) => el.open")
            assert page.locator("#continuousCommandSubmit").is_enabled()
            original = client.get("/interactive/continuous/sessions/browser-r7d/configuration")
            assert original.status_code == 200, original.text
            assert original.json()["native_initial_values"]["orbit_radius_m"] == 7200000.
            assert original.json()["native_initial_values"]["battery_capacity_wh"] == 210.
            assert original.json()["native_initial_values"]["initial_soc"] == .7
            assert original.json()["native_initial_values"]["rw_initial_speed_rad_s_0"] == -75.
            assert original.json()["native_initial_values"]["rw_max_torque_nm"] == .08
            body_rate_keys = [f"initial_body_rate_{axis}_rad_s" for axis in "xyz"]
            expected_body_rate = [-.003, 0., .006]
            assert [original.json()["native_initial_values"][key] for key in body_rate_keys] == expected_body_rate
            assert "rw_initial_speed_rad_s_3" not in original.json()["native_initial_values"]
            assert original.json()["editable_after_prepare"] is False
            folded_proof = _navigation_snapshot(page, "#continuousInitialConfigStatus", "created-form-folded", tmp_path, navigation_records)
            assert any(item["id"] == "compactContinuousCreate" and not item["open"] for item in folded_proof["details"])
            assert "配置在模型创建后不可修改" in folded_proof["textContent"]
            assert folded_proof["innerText"] == ""
            _reveal_with_keyboard(page, "#continuousInitialConfigStatus", "created-form-status", tmp_path, navigation_records)
            assert "配置在模型创建后不可修改" in page.locator("#continuousInitialConfigStatus").inner_text()
            _reveal_with_keyboard(page, "#continuousWriterEpoch", "runtime-diagnostics", tmp_path, navigation_records)
            assert page.locator("#continuousWriterEpoch").inner_text() == "1"
            _reveal_with_keyboard(page, "#continuousEnduranceInterval", "endurance-menu", tmp_path, navigation_records)
            page.locator("#continuousEnduranceInterval").select_option("1")
            page.locator("#continuousEnduranceStart").click()
            page.wait_for_function(
                "() => document.querySelector('#continuousEnduranceStatus').textContent === 'RECORDING'",
                timeout=12000,
            )
            page.locator("#continuousOperation").select_option("eps.load.set")
            page.locator("#continuousCatalogFields [data-command-field='load_id']").select_option("heater")
            page.locator("#continuousCatalogFields [data-command-field='enabled']").check()
            page.locator("#continuousExecuteAt").fill("0.2")
            page.locator("#continuousCommandForm button[type=submit]").click()
            page.locator("#continuousAckList").get_by_text("QUEUED", exact=False).first.wait_for(timeout=10000)
            page.locator("#continuousOperation").select_option("adcs.target.set")
            page.locator("#continuousExecuteAt").fill("0.2")
            page.locator("#continuousCommandForm button[type=submit]").click()
            page.locator("#continuousAckList").get_by_text("QUEUED", exact=False).first.wait_for(
                timeout=10000,
            )
            page.locator("#continuousStartBtn").click()
            page.wait_for_function(
                "() => document.querySelector('#continuousOrbit').textContent.includes('7000000')",
                timeout=15000,
            )
            # R1.3 operational device list is interactive even when a protocol-double
            # does not provide physical measurements; missing values remain unavailable.
            page.get_by_role('button', name='测控通信 / 发射机 · 不可用').click()
            assert page.locator('#continuousDeviceSelectedName').inner_text() == '测控通信 / 发射机'
            assert 'is-selected' in page.locator('#mechanismNodeComm').get_attribute('class').split()
            assert '不可用' in page.locator('#continuousDeviceSelectedDetail').inner_text()
            link_button = page.locator('#continuousDeviceModelLinks [data-link-id="comm-rate"]')
            assert link_button.is_visible()
            link_button.click()
            assert link_button.get_attribute('aria-pressed') == 'true'
            assert 'is-selected' in page.locator('#mechanismLinkCommDownlink').get_attribute('class').split()
            page.locator('#mechanismLinkBusAdcs').focus()
            page.locator('#mechanismLinkBusAdcs').press('Enter')
            assert page.locator('#mechanismLinkBusAdcs').get_attribute('aria-pressed') == 'true'
            page.locator('#continuousDeviceModelList [data-device-id="adcs"]').click()
            assert page.locator('#continuousDeviceSelectedName').inner_text() == '姿态控制 / 反作用轮'
            assert 'is-selected' in page.locator('#mechanismNodeAdcs').get_attribute('class').split()
            page.locator('#mechanismNodeSolar').click()
            assert page.locator('#continuousDeviceSelectedName').inner_text() == '太阳电池阵'
            page.locator('#mechanismNodeBattery').focus()
            page.locator('#mechanismNodeBattery').press('Enter')
            assert page.locator('#continuousDeviceSelectedName').inner_text() == '蓄电池'
            page.locator('#realtimeSpacecraftCanvas').wait_for(state='visible')
            assert page.locator('#realtimeSpacecraftCanvas').evaluate('(canvas) => canvas.getBoundingClientRect().width > 0 && canvas.getBoundingClientRect().height > 0')
            page.wait_for_function('() => Boolean(window.SatRealtimeSpacecraftModel)', timeout=10000)
            page.evaluate("window.SatRealtimeSpacecraftModel.selectDevice('solar')")
            assert page.locator('#continuousDeviceSelectedName').inner_text() == '太阳电池阵'
            page.evaluate("window.SatRealtimeSpacecraftModel.selectDevice('comm')")
            assert page.locator('#continuousDeviceSelectedName').inner_text() == '测控通信 / 发射机'
            page.evaluate("window.SatRealtimeSpacecraftModel.selectLink('downlink')")
            assert page.locator("#continuousDeviceModelLinks [data-link-id='comm-rate']").get_attribute('aria-pressed') == 'true'
            # Browser-level deterministic model probe; these injected frames are
            # test fixtures, not claims about the native Basilisk physical run.
            motion = page.evaluate("""() => {
                const model=window.SatRealtimeSpacecraftModel;
                const frame=(seq,t,quality='GOOD',speed=2,power=20)=>({
                  quality,session_id:'r13-browser-probe',stream:'whole.adcs',
                  sequence:seq,sim_time_s:t,
                  values:{'adcs.rw.measured_speed_rad_s_0':speed}
                });
                const eps=(seq,t,power)=>({
                  quality:'GOOD',session_id:'r13-browser-probe',stream:'whole.eps',
                  sequence:seq,sim_time_s:t,
                  values:{'eps.branch.adcs_power_w':power}
                });
                model.update({adcs:frame(0,0),eps:eps(0,0,20)});
                const initial=model.diagnostics();
                model.update({adcs:frame(1,0.5),eps:eps(1,0.5,20)});
                const stepped=model.diagnostics();
                model.update({adcs:frame(1,0.5),eps:eps(1,0.5,20)});
                const paused=model.diagnostics();
                model.update({adcs:frame(0,0,'GOOD',99),eps:eps(0,0,999)});
                const stale=model.diagnostics();
                model.update({adcs:frame(2,1,'INVALID'),eps:eps(2,1,0)});
                const invalid=model.diagnostics();
                model.update({adcs:null,eps:null,comm:null,thermal:null});
                return {initial,stepped,paused,stale,invalid};
            }""")
            assert abs(motion['stepped']['wheelAngles'][0] - motion['initial']['wheelAngles'][0] - 1.0) < 1e-6
            assert motion['paused']['wheelAngles'] == motion['stepped']['wheelAngles']
            assert motion['stepped']['flowPhases']['adcs'] > motion['initial']['flowPhases']['adcs']
            assert motion['paused']['flowPhases']['adcs'] == motion['stepped']['flowPhases']['adcs']
            assert motion['stale']['wheelAngles'] == motion['stepped']['wheelAngles']
            assert motion['stale']['values']['adcs'] == motion['stepped']['values']['adcs']
            assert motion['stale']['streamTimes'] == motion['stepped']['streamTimes']
            assert motion['invalid']['wheelAngles'] == motion['paused']['wheelAngles']
            assert motion['invalid']['active']['adcs'] is False
            # Leaving the wizard must not stop the live session; the wizard
            # should offer a direct re-entry action for the same session.
            active_session_id = page.locator("#continuousSelectedSessionSummary strong").inner_text()
            page.locator("#continuousWizardBackBtn").click()
            resume = page.locator("#wizardOptions [data-wizard-resume='continuous_realtime']")
            resume.wait_for(state="visible", timeout=10000)
            assert active_session_id in resume.inner_text()
            resume.click()
            page.locator("#continuousView").wait_for(state="visible", timeout=10000)
            page.wait_for_function(
                "() => document.querySelector('#continuousState').dataset.state === 'RUNNING'",
                timeout=10000,
            )
            assert page.locator("#continuousSelectedSessionSummary strong").inner_text() == active_session_id
            page.wait_for_function(
                "() => document.querySelector('#continuousAckList').textContent.includes('ACKED')",
                timeout=15000,
            )
            assert "adcs.target.set" in running[0].commands
            assert "eps.load.set" in running[0].commands
            # This protocol fixture deliberately sends null SOC; never show 0%.
            assert page.locator("#continuousSoc").inner_text() == "—"
            page.locator("#continuousSignal").select_option("eps.battery_soc")
            # Null samples are rejected before numeric scale computation, no JS errors.
            assert page.locator("#continuousChart").is_visible()
            page.locator("#continuousSignal").select_option("orbit.radius_m")
            assert page.locator("#continuousChart").is_visible()
            rw4_option = page.locator("#continuousRw4SignalOption")
            assert rw4_option.evaluate("(el) => el.disabled"), rw4_option.evaluate(
                "(el) => el.outerHTML"
            )
            page.wait_for_function(
                "() => document.querySelector('#continuousDurableFrames').textContent !== '—'",
                timeout=15000,
            )
            assert float(page.locator("#continuousWallElapsed").inner_text().split(" ")[0]) >= 0.
            assert page.locator("#continuousResidentBytes").inner_text() != "—"
            assert page.locator("#continuousDiskStatus").inner_text().find(" / ") > 0
            assert int(page.locator("#continuousDurableFrames").inner_text()) > 0
            active_window = client.get(
                "/interactive/sessions/browser-r7d/telemetry-history/whole.continuous",
                params={"start_s": 0, "end_s": 60, "fields": "orbit.radius_m"},
            )
            assert active_window.status_code == 409
            assert active_window.json()["detail"]["reason_code"] == (
                "HISTORY_REQUIRES_PAUSED_OR_TERMINAL_SESSION"
            )
            page.wait_for_function(
                "() => Number(document.querySelector('#continuousEnduranceSamples').textContent) >= 2",
                timeout=15000,
            )
            page.locator("#continuousEnduranceStop").click()
            page.wait_for_function(
                "() => document.querySelector('#continuousEnduranceStatus').textContent === 'FINISHED'",
                timeout=12000,
            )
            assert page.locator("#continuousEnduranceEligible").inner_text() == "未达到"
            assert page.locator("#continuousEnduranceEvidence").is_enabled()
            assert page.locator("#continuousEnduranceSummary").is_enabled()
            page.locator("#continuousEnduranceAuditBtn").click()
            page.locator("#continuousEnduranceAuditResult").get_by_text(
                "证据完整，但尚未满足 24h 验收条件", exact=False,
            ).wait_for(timeout=10000)
            assert "原始状态事件" in page.locator("#continuousEnduranceAuditResult").inner_text()
            assert "ACK/Outbox" in page.locator("#continuousEnduranceAuditResult").inner_text()
            assert page.locator("#continuousRecoveryAuditBtn").is_disabled()
            page.locator("[data-continuous-action='pause']").click()
            page.wait_for_function(
                "() => document.querySelector('#continuousState').dataset.state === 'PAUSED'",
                timeout=12000,
            )
            assert page.locator("#continuousState").inner_text() == "已暂停"
            page.locator("#wizardRealtimeBackBtn").click()
            assert any("实时会话仍处于活动状态" in message for message in dialog_messages)
            page.locator("#wizardOptions [data-wizard-mode='continuous_realtime']").wait_for(state="visible", timeout=15000)
            page.locator("#wizardOptions [data-wizard-mode='continuous_realtime']").click()
            page.locator("#continuousView").wait_for(state="visible", timeout=15000)
            assert page.locator("#continuousState").inner_text() == "已暂停"
            assert page.locator("#continuousState").get_attribute("title") == "PAUSED"
            # A paused session permits verified historical retrieval from
            # durable workspace, not from the browser's 280-frame replay ring.
            _reveal_with_keyboard(page, "#continuousHistoryQueryBtn", "history-menu", tmp_path, navigation_records)
            page.locator("#continuousHistoryStart").fill("0")
            page.locator("#continuousHistoryEnd").fill("60")
            page.locator("#continuousHistoryQueryBtn").click()
            page.locator("#continuousHistoryStatus").get_by_text(
                "哈希链已验证", exact=False,
            ).wait_for(timeout=15000)
            assert "无抽样/插值" in page.locator("#continuousHistoryStatus").inner_text()
            assert "orbit.radius_m" in page.locator("#continuousHistoryLegend").inner_text()
            assert page.locator("#continuousHistoryChart").is_visible()
            raw = client.get(
                "/interactive/sessions/browser-r7d/telemetry-history/whole.continuous",
                params={
                    "start_s": 0, "end_s": 60, "fields": "orbit.radius_m,adcs.pointing_error_deg",
                },
            )
            assert raw.status_code == 200, raw.text
            assert raw.json()["exact_original_samples"] is True
            assert raw.json()["frame_count"] > 0
            assert raw.json()["source"] == "hash_verified_append_only_workspace"
            _reveal_with_keyboard(page, "#continuousRecoveryAuditBtn", "recovery-menu", tmp_path, navigation_records)
            page.locator("#continuousRecoveryAuditBtn").click()
            page.wait_for_function(
                "() => document.querySelector('#continuousRecoveryVerdict').textContent === 'BLOCKED'",
                timeout=12000,
            )
            assert page.locator("#continuousRecoveryOwnerTotal").inner_text() == "12"
            assert page.locator("#continuousRecoveryOwnerRestorable").inner_text() == "0"
            assert page.locator("#continuousRecoveryExportBtn").is_enabled()
            assert page.locator("#continuousRecoveryOwners .continuous-log-item").count() == 12
            page.locator("[data-continuous-action='stop']").click()
            page.wait_for_function(
                "() => document.querySelector('#continuousState').dataset.state === 'COMPLETED'",
                timeout=15000,
            )
            assert not page.locator("#continuousStartBtn").is_enabled()
            page.locator("#continuousOperation").select_option("eps.load.set")
            assert page.locator("#continuousCommandSubmit").is_disabled()

            # New four-wheel session: RW4 selector stays disabled until real
            # stream-shaped data arrives, then can be chosen for the chart.
            _reveal_with_keyboard(page, "#continuousSessionId", "new-rw4-session-form", tmp_path, navigation_records)
            page.locator("#continuousSessionId").fill("browser-rw4")
            page.locator('[data-native-key="rw_configuration"]').select_option("pyramid_4")
            page.locator('[data-native-key="rw_initial_speed_rad_s_3"]').fill("77")
            page.locator("#continuousCreateForm button[type=submit]").click()
            page.wait_for_function(
                "() => document.querySelector('#continuousState').dataset.state === 'READY'",
                timeout=15000,
            )
            rw4_option = page.locator("#continuousRw4SignalOption")
            assert rw4_option.evaluate("(el) => el.disabled"), rw4_option.evaluate(
                "(el) => el.outerHTML"
            )
            assert running[-1].rw4 is True
            page.locator("#continuousStartBtn").click()
            page.wait_for_function(
                "() => !document.querySelector('#continuousRw4SignalOption').disabled",
                timeout=15000,
            )
            page.locator("#continuousSignal").select_option("adcs.rw.speed_rad_s_3")
            assert page.locator("#continuousSignal").input_value() == "adcs.rw.speed_rad_s_3"
            with page.expect_response(lambda response: response.url.endswith("/endurance/status")):
                page.locator("#continuousRefreshBtn").click()
            assert page.locator("#continuousSignal").input_value() == "adcs.rw.speed_rad_s_3"
            page.locator("[data-continuous-action='stop']").click()
            page.wait_for_function(
                "() => document.querySelector('#continuousState').dataset.state === 'COMPLETED'",
                timeout=15000,
            )
            assert failures == [], failures
        finally:
            browser.close()

    assert len(created_specs) >= 1
    submitted = created_specs[0].task_spec["parameters"]["values"]
    assert [submitted[key] for key in body_rate_keys] == expected_body_rate




def test_simplified_monitor_can_schedule_a_normal_telecommand_at_future_sim_time(tmp_path):
    playwright_module = pytest.importorskip("playwright.sync_api")
    app = create_app(
        artifacts_root=tmp_path / "artifacts",
        runs_root=tmp_path / "runs",
        embedded_worker=False,
        auth_mode="disabled",
    )
    with TestClient(app) as client, playwright_module.sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            executable_path=os.environ.get("SAT_SIM_BROWSER_EXECUTABLE"),
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_page(locale="zh-CN")
            failures = []
            page.on("pageerror", lambda exc: failures.append(str(exc)))
            page.set_content("<main id='timed-scene'></main>")
            page.add_script_tag(content="""
                window.wholePowerBranches = [];
                window.json = async () => ({auth: {principal: {roles: ['operator']}}});
                Object.defineProperty(window.crypto, 'randomUUID', {
                    value: () => 'timed-test-command-id',
                    configurable: true,
                });
            """)
            scene_script = client.get("/assets/live-scenes.js")
            script = client.get("/assets/live-object-view.js")
            assert scene_script.status_code == script.status_code == 200
            page.add_script_tag(content=scene_script.text)
            page.add_script_tag(content=script.text)
            page.evaluate("""() => {
                const controller = new AbortController();
                window.__timedCommands = [];
                window.__timedUi = mountLiveCommands(
                    document.querySelector('#timed-scene'),
                    controller.signal,
                    async (command_id, operation, target, parameters, execute_at_sim_time_s) => {
                        window.__timedCommands.push({
                            command_id, operation, target, parameters, execute_at_sim_time_s,
                        });
                        return {command_id, sequence: 1, state: 'QUEUED', sim_time_s: 1.25};
                    },
                    async () => ({acks: []}),
                    'r1-timed-command'
                );
                window.__timedUi.observe({state: 'RUNNING'});
                document.body.append(window.__timedUi.openButton);
                window.__timedUi.publishFrame({t: 1.25, values: {'mission.mode_code': 0}});
            }""")
            page.locator("button.live-open-command").click()
            dialog = page.locator("dialog.live-command-dialog")
            dialog.locator('select[name="operation"]').select_option("session.mode.set")
            dialog.locator('[name="mode"]').select_option("downlink")
            dialog.get_by_text("定时执行", exact=True).click()
            dialog.locator('[name="execute_at_sim_time_s"]').fill("5.5")
            dialog.locator('button[type="submit"]').click()
            _wait_for_command_submission(page, "__timedCommands", 1, failures)
            sent = page.evaluate("window.__timedCommands[0]")
            assert sent["operation"] == "session.mode.set"
            assert sent["parameters"] == {"mode": "downlink"}
            assert sent["execute_at_sim_time_s"] == 5.5
            assert "预定 5.50 s" in page.locator("[data-command-ack]").inner_text()
            assert failures == []
        finally:
            browser.close()


def test_simplified_monitor_sends_eps_branch_limit_and_reads_actual_power_feedback(tmp_path):
    playwright_module = pytest.importorskip("playwright.sync_api")
    app = create_app(
        artifacts_root=tmp_path / "artifacts",
        runs_root=tmp_path / "runs",
        embedded_worker=False,
        auth_mode="disabled",
    )
    with TestClient(app) as client, playwright_module.sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            executable_path=os.environ.get("SAT_SIM_BROWSER_EXECUTABLE"),
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_page(locale="zh-CN")
            failures = []
            page.on("pageerror", lambda exc: failures.append(str(exc)))
            page.set_content("<main id='eps-scene'></main>")
            page.add_script_tag(content="""
                window.wholePowerBranches = [];
                window.json = async () => ({auth: {principal: {roles: ['operator']}}});
                Object.defineProperty(window.crypto, 'randomUUID', {
                    value: () => 'eps-limit-test-command-id',
                    configurable: true,
                });
            """)
            scene_script = client.get("/assets/live-scenes.js")
            script = client.get("/assets/live-object-view.js")
            assert scene_script.status_code == script.status_code == 200
            page.add_script_tag(content=scene_script.text)
            page.add_script_tag(content=script.text)
            page.evaluate("""() => {
                const controller = new AbortController();
                window.__epsCommands = [];
                window.__epsUi = mountLiveCommands(
                    document.querySelector('#eps-scene'),
                    controller.signal,
                    async (command_id, operation, target, parameters) => {
                        window.__epsCommands.push({command_id, operation, target, parameters});
                        return {command_id, sequence: 1, state: 'ACKED', sim_time_s: 0.5};
                    },
                    async () => ({acks: []}),
                    'r1-eps-branch-limit'
                );
                window.__epsUi.observe({state: 'RUNNING'});
                document.body.append(window.__epsUi.openButton);
                window.__epsUi.publishFrame({
                    t: 0.5,
                    values: {
                        'eps.pdu.adcs_limit_w': 50,
                        'eps.pdu.adcs_requested_power_w': 12,
                        'eps.pdu.adcs_delivered_power_w': 12,
                        'eps.pdu.adcs_limited_power_w': 0,
                    },
                });
            }""")
            page.locator("button.live-open-command").click()
            dialog = page.locator("dialog.live-command-dialog")
            operation = dialog.locator('select[name="operation"]')
            assert not operation.locator('option[value="eps.branch.limit.set"]').evaluate("(node) => node.hidden")
            operation.select_option("eps.branch.limit.set")
            dialog.locator('[name="branch"]').select_option("adcs")
            dialog.locator('[name="limit_w"]').fill("0")
            dialog.locator('button[type="submit"]').click()
            _wait_for_command_submission(page, "__epsCommands", 1, failures)
            sent = page.evaluate("window.__epsCommands[0]")
            assert sent["operation"] == "eps.branch.limit.set"
            assert sent["target"] == "whole_spacecraft"
            assert sent["parameters"] == {"branch": "adcs", "limit_w": 0}
            page.evaluate("""() => window.__epsUi.publishFrame({
                t: 0.5,
                values: {
                    'eps.pdu.adcs_limit_w': 0,
                    'eps.pdu.adcs_requested_power_w': 12,
                    'eps.pdu.adcs_delivered_power_w': 0,
                    'eps.pdu.adcs_limited_power_w': 12,
                },
            })""")
            effect = page.locator("[data-command-effect]").inner_text()
            assert "姿控支路" in effect
            assert "上限 0.0 W" in effect
            assert "实际供电 0.0 W" in effect
            assert "限制 12.0 W" in effect
            assert failures == []
        finally:
            browser.close()


def test_simplified_monitor_sends_normal_thermal_commands_and_reads_native_effect_fields(tmp_path):
    playwright_module = pytest.importorskip("playwright.sync_api")
    app = create_app(
        artifacts_root=tmp_path / "artifacts",
        runs_root=tmp_path / "runs",
        embedded_worker=False,
        auth_mode="disabled",
    )
    with TestClient(app) as client, playwright_module.sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            executable_path=os.environ.get("SAT_SIM_BROWSER_EXECUTABLE"),
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_page(locale="zh-CN")
            failures = []
            page.on("pageerror", lambda exc: failures.append(str(exc)))
            page.set_content("<main id='thermal-scene'></main>")
            page.add_script_tag(content="""
                window.wholePowerBranches = [];
                window.json = async () => ({auth: {principal: {roles: ['operator']}}});
                Object.defineProperty(window.crypto, 'randomUUID', {
                    value: () => 'thermal-test-command-id',
                    configurable: true,
                });
            """)
            scene_script = client.get("/assets/live-scenes.js")
            script = client.get("/assets/live-object-view.js")
            assert scene_script.status_code == script.status_code == 200
            page.add_script_tag(content=scene_script.text)
            page.add_script_tag(content=script.text)
            page.evaluate("""() => {
                const controller = new AbortController();
                window.__thermalCommands = [];
                window.__thermalUi = mountLiveCommands(
                    document.querySelector('#thermal-scene'),
                    controller.signal,
                    async (command_id, operation, target, parameters) => {
                        window.__thermalCommands.push({command_id, operation, target, parameters});
                        return {command_id, sequence: 1, state: 'ACKED', sim_time_s: 0.5};
                    },
                    async () => ({acks: []}),
                    'r1-normal-thermal'
                );
                window.__thermalUi.observe({state: 'RUNNING'});
                document.body.append(window.__thermalUi.openButton);
                window.__thermalUi.publishFrame({
                    t: 0.5,
                    values: {'mission.mode_code': 0},
                });
            }""")
            page.locator("button.live-open-command").click()
            dialog = page.locator("dialog.live-command-dialog")
            operation = dialog.locator('select[name="operation"]')
            operation.select_option("thermal.heater.control.set")
            dialog.locator('[name="mode"]').select_option("on")
            dialog.locator('button[type="submit"]').click()
            _wait_for_command_submission(page, "__thermalCommands", 1, failures)
            sent = page.evaluate("window.__thermalCommands[0]")
            assert sent["operation"] == "thermal.heater.control.set"
            assert sent["target"] == "whole_spacecraft"
            assert sent["parameters"] == {"mode": "on"}
            page.evaluate("""() => window.__thermalUi.publishFrame({
                t: 0.5,
                values: {
                    'mission.mode_code': 0,
                    'thermal.heater.heater_on': true,
                    'thermal.heater.power_w': 12,
                },
            })""")
            assert "加热器实际开启" in page.locator("[data-command-effect]").inner_text()
            assert "12.0 W" in page.locator("[data-command-effect]").inner_text()

            page.locator("button.live-open-command").click()
            operation.select_option("thermal.heater.parameters.set")
            dialog.locator('[name="setpoint_k"]').fill("26.85")
            dialog.locator('[name="hysteresis_k"]').fill("4")
            dialog.locator('[name="power_w"]').fill("6")
            dialog.locator('button[type="submit"]').click()
            page.wait_for_function("window.__thermalCommands.length === 2")
            configured = page.evaluate("window.__thermalCommands[1]")
            assert configured["operation"] == "thermal.heater.parameters.set"
            assert configured["target"] == "whole_spacecraft"
            assert configured["parameters"] == {
                "setpoint_k": 300, "hysteresis_k": 4, "power_w": 6,
            }
            page.evaluate("""() => window.__thermalUi.publishFrame({
                t: 0.5,
                values: {
                    'mission.mode_code': 0,
                    'thermal.heater.heater_on': true,
                    'thermal.heater.node_temp_k': 289,
                    'thermal.heater.power_w': 6,
                    'thermal.heater.delivered_heat_w': 5.7,
                    'thermal.heater.setpoint_k': 300,
                    'thermal.heater.hysteresis_k': 4,
                    'thermal.heater.max_power_w': 6,
                },
            })""")
            effect = page.locator("[data-command-effect]").inner_text()
            assert "设定 26.85 °C" in effect
            assert "回差 4.0 K" in effect
            assert "功率上限 6.0 W" in effect

            page.locator("button.live-open-command").click()
            operation.select_option("eps.load.set")
            dialog.locator('[name="load_id"]').select_option("adcs")
            dialog.locator('[name="enabled"]').select_option("off")
            dialog.locator('button[type="submit"]').click()
            page.wait_for_function("window.__thermalCommands.length === 3")
            adcs_load = page.evaluate("window.__thermalCommands[2]")
            assert adcs_load["operation"] == "eps.load.set"
            assert adcs_load["target"] == "subsystem.eps"
            assert adcs_load["parameters"] == {"load_id": "adcs", "enabled": False}
            page.evaluate("""() => window.__thermalUi.publishFrame({
                t: 0.5,
                values: {
                    'mission.mode_code': 0,
                    'eps.pdu.adcs_enabled': 0,
                    'eps.loads.adcs_power_w': 0,
                },
            })""")
            assert "姿控 · 支路未获供电 · 实耗 0.0 W" in page.locator("[data-command-effect]").inner_text()
            assert failures == []
        finally:
            browser.close()


def test_simplified_monitor_sends_normal_propulsion_burn_and_stop_commands(tmp_path):
    playwright_module = pytest.importorskip("playwright.sync_api")
    app = create_app(
        artifacts_root=tmp_path / "artifacts",
        runs_root=tmp_path / "runs",
        embedded_worker=False,
        auth_mode="disabled",
    )
    with TestClient(app) as client, playwright_module.sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            executable_path=os.environ.get("SAT_SIM_BROWSER_EXECUTABLE"),
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_page(locale="zh-CN")
            failures = []
            page.on("pageerror", lambda exc: failures.append(str(exc)))
            page.set_content("<main id='propulsion-scene'></main>")
            page.add_script_tag(content="""
                window.wholePowerBranches = [];
                window.json = async () => ({auth: {principal: {roles: ['operator']}}});
                Object.defineProperty(window.crypto, 'randomUUID', {
                    value: () => 'propulsion-test-command-id',
                    configurable: true,
                });
            """)
            scene_script = client.get("/assets/live-scenes.js")
            script = client.get("/assets/live-object-view.js")
            assert scene_script.status_code == script.status_code == 200
            page.add_script_tag(content=scene_script.text)
            page.add_script_tag(content=script.text)
            page.evaluate("""() => {
                const controller = new AbortController();
                window.__propulsionCommands = [];
                window.__propulsionUi = mountLiveCommands(
                    document.querySelector('#propulsion-scene'),
                    controller.signal,
                    async (command_id, operation, target, parameters) => {
                        window.__propulsionCommands.push({command_id, operation, target, parameters});
                        return {command_id, sequence: window.__propulsionCommands.length,
                            state: 'ACKED', sim_time_s: 0.5};
                    },
                    async () => ({acks: []}),
                    'r1-normal-propulsion'
                );
                window.__propulsionUi.observe({state: 'RUNNING'});
                document.body.append(window.__propulsionUi.openButton);
                window.__propulsionUi.publishFrame({t: 0.5, values: {'propulsion.enabled': 0}});
            }""")
            page.locator("button.live-open-command").click()
            dialog = page.locator("dialog.live-command-dialog")
            operation = dialog.locator('select[name="operation"]')
            assert operation.locator('option[value="propulsion.burn.set"]').evaluate("(node) => node.hidden")
            page.evaluate("""() => window.__propulsionUi.publishFrame({
                t: 0.5,
                values: {
                    'propulsion.enabled': 1,
                    'propulsion.thruster_count': 2,
                    'propulsion.min_pulse_s': 0.05,
                    'propulsion.burn_permitted': 1,
                    'propulsion.burn_request_status': 0,
                    'propulsion.burn_active': 0,
                    'propulsion.total_thrust_n': 0,
                    'propulsion.fuel_mass_kg': 1,
                },
            })""")
            assert not operation.locator('option[value="propulsion.burn.set"]').evaluate("(node) => node.hidden")
            operation.select_option("propulsion.burn.set")
            dialog.locator('[name="action"]').select_option("start")
            dialog.locator('[name="thruster_index"]').select_option("1")
            dialog.locator('[name="duration_s"]').fill("0.5")
            dialog.locator('button[type="submit"]').click()
            _wait_for_command_submission(page, "__propulsionCommands", 1, failures)
            started = page.evaluate("window.__propulsionCommands[0]")
            assert started["operation"] == "propulsion.burn.set"
            assert started["target"] == "whole_spacecraft"
            assert started["parameters"] == {
                "action": "start", "thruster_index": 1, "duration_s": 0.5,
            }
            page.evaluate("""() => window.__propulsionUi.publishFrame({
                t: 0.5,
                values: {
                    'propulsion.enabled': 1,
                    'propulsion.burn_permitted': 1,
                    'propulsion.burn_request_status': 2,
                    'propulsion.burn_active': 1,
                    'propulsion.thruster_count': 2,
                    'propulsion.total_thrust_n': 0.08,
                    'propulsion.fuel_mass_kg': 0.999,
                },
            })""")
            effect = page.locator("[data-command-effect]").inner_text()
            assert "点火执行中" in effect
            assert "0.0800 N" in effect

            page.locator("button.live-open-command").click()
            operation.select_option("propulsion.burn.set")
            dialog.locator('[name="action"]').select_option("stop")
            assert dialog.locator('[name="duration_s"]').is_hidden()
            dialog.locator('button[type="submit"]').click()
            page.wait_for_function("window.__propulsionCommands.length === 2")
            stopped = page.evaluate("window.__propulsionCommands[1]")
            assert stopped["parameters"] == {
                "action": "stop", "thruster_index": 1, "duration_s": 0,
            }
            page.evaluate("""() => window.__propulsionUi.publishFrame({
                t: 0.5,
                values: {
                    'propulsion.enabled': 1,
                    'propulsion.burn_permitted': 1,
                    'propulsion.burn_request_status': 4,
                    'propulsion.burn_active': 0,
                    'propulsion.total_thrust_n': 0,
                    'propulsion.fuel_mass_kg': 0.999,
                },
            })""")
            assert "推进点火已停止" in page.locator("[data-command-effect]").inner_text()
            assert failures == []
        finally:
            browser.close()



def test_simplified_monitor_switches_adcs_strategy_and_reports_loop_state(tmp_path):
    playwright_module = pytest.importorskip("playwright.sync_api")
    app = create_app(
        artifacts_root=tmp_path / "artifacts",
        runs_root=tmp_path / "runs",
        embedded_worker=False,
        auth_mode="disabled",
    )
    with TestClient(app) as client, playwright_module.sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            executable_path=os.environ.get("SAT_SIM_BROWSER_EXECUTABLE"),
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_page(locale="zh-CN")
            failures = []
            page.on("pageerror", lambda exc: failures.append(str(exc)))
            page.set_content("<main id='adcs-scene'></main>")
            page.add_script_tag(content="""
                window.wholePowerBranches = [];
                window.json = async () => ({auth: {principal: {roles: ['operator']}}});
                Object.defineProperty(window.crypto, 'randomUUID', {
                    value: () => 'adcs-test-command-id',
                    configurable: true,
                });
            """)
            scene_script = client.get("/assets/live-scenes.js")
            script = client.get("/assets/live-object-view.js")
            assert scene_script.status_code == script.status_code == 200
            page.add_script_tag(content=scene_script.text)
            page.add_script_tag(content=script.text)
            page.evaluate("""() => {
                const controller = new AbortController();
                window.__adcsCommands = [];
                window.__adcsUi = mountLiveCommands(
                    document.querySelector('#adcs-scene'),
                    controller.signal,
                    async (command_id, operation, target, parameters) => {
                        window.__adcsCommands.push({command_id, operation, target, parameters});
                        return {command_id, sequence: window.__adcsCommands.length,
                            state: 'ACKED', sim_time_s: 0.5};
                    },
                    async () => ({acks: []}),
                    'r1-normal-adcs'
                );
                window.__adcsUi.observe({state: 'RUNNING'});
                document.body.append(window.__adcsUi.openButton);
                window.__adcsUi.publishFrame({
                    t: 0.5,
                    values: {
                        'adcs.control.strategy_code': 0,
                        'adcs.control.loop_enabled': 1,
                        'adcs.control.active': 1,
                    },
                });
            }""")
            page.locator("button.live-open-command").click()
            dialog = page.locator("dialog.live-command-dialog")
            operation = dialog.locator('select[name="operation"]')
            operation.select_option("adcs.strategy.set")
            dialog.locator('[name="strategy"]').select_option("coast")
            dialog.locator('button[type="submit"]').click()
            _wait_for_command_submission(page, "__adcsCommands", 1, failures)
            strategy_command = page.evaluate("window.__adcsCommands[0]")
            assert strategy_command["operation"] == "adcs.strategy.set"
            assert strategy_command["target"] == "subsystem.adcs"
            assert strategy_command["parameters"] == {"strategy": "coast"}
            page.evaluate("""() => window.__adcsUi.publishFrame({
                t: 0.5,
                values: {
                    'adcs.control.strategy_code': 1,
                    'adcs.control.loop_enabled': 1,
                    'adcs.control.active': 0,
                },
            })""")
            effect = page.locator("[data-command-effect]").inner_text()
            assert "关闭姿态反馈" in effect
            assert "闭环已启用" in effect
            assert "控制输出关闭" in effect

            page.locator("button.live-open-command").click()
            operation.select_option("adcs.control.set")
            dialog.locator('[name="enabled"]').select_option("off")
            dialog.locator('button[type="submit"]').click()
            page.wait_for_function("window.__adcsCommands.length === 2")
            control_command = page.evaluate("window.__adcsCommands[1]")
            assert control_command["operation"] == "adcs.control.set"
            assert control_command["parameters"] == {"enabled": False}
            page.evaluate("""() => window.__adcsUi.publishFrame({
                t: 0.5,
                values: {
                    'adcs.control.strategy_code': 1,
                    'adcs.control.loop_enabled': 0,
                    'adcs.control.active': 0,
                },
            })""")
            effect = page.locator("[data-command-effect]").inner_text()
            assert "闭环已停用" in effect
            assert failures == []
        finally:
            browser.close()



def test_simplified_monitor_loads_and_controls_native_mission_timeline(tmp_path):
    playwright_module = pytest.importorskip("playwright.sync_api")
    app = create_app(
        artifacts_root=tmp_path / "artifacts",
        runs_root=tmp_path / "runs",
        embedded_worker=False,
        auth_mode="disabled",
    )
    with TestClient(app) as client, playwright_module.sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            executable_path=os.environ.get("SAT_SIM_BROWSER_EXECUTABLE"),
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_page(locale="zh-CN")
            failures = []
            page.on("pageerror", lambda exc: failures.append(str(exc)))
            page.set_content("<main id='timeline-scene'></main>")
            page.add_script_tag(content="""
                window.wholePowerBranches = [];
                window.json = async () => ({auth: {principal: {roles: ['operator']}}});
                Object.defineProperty(window.crypto, 'randomUUID', {
                    value: () => 'mission-timeline-test-id',
                    configurable: true,
                });
            """)
            scene_script = client.get("/assets/live-scenes.js")
            script = client.get("/assets/live-object-view.js")
            assert scene_script.status_code == script.status_code == 200
            page.add_script_tag(content=scene_script.text)
            page.add_script_tag(content=script.text)
            page.evaluate("""() => {
                const controller = new AbortController();
                window.__timelineCommands = [];
                window.__timelineUi = mountLiveCommands(
                    document.querySelector('#timeline-scene'),
                    controller.signal,
                    async (command_id, operation, target, parameters) => {
                        window.__timelineCommands.push({command_id, operation, target, parameters});
                        return {command_id, sequence: window.__timelineCommands.length,
                            state: 'ACKED', sim_time_s: 0.5};
                    },
                    async () => ({acks: []}),
                    'r1-mission-timeline'
                );
                window.__timelineUi.observe({state: 'RUNNING'});
                document.body.append(window.__timelineUi.openButton);
                window.__timelineUi.publishFrame({
                    t: 0.5,
                    values: {
                        'mission.timeline.status': 0,
                        'mission.timeline.completed_steps': 0,
                        'mission.timeline.remaining_steps': 0,
                        'mission.timeline.total_steps': 0,
                    },
                });
            }""")
            page.locator("button.live-open-command").click()
            dialog = page.locator("dialog.live-command-dialog")
            operation = dialog.locator('select[name="operation"]')
            operation.select_option("mission.timeline.load")
            dialog.locator('[name="schedule"]').fill(
                "5,observation\n30,downlink\n45,safe"
            )
            dialog.locator('button[type="submit"]').click()
            _wait_for_command_submission(page, "__timelineCommands", 1, failures)
            loaded = page.evaluate("window.__timelineCommands[0]")
            assert loaded["operation"] == "mission.timeline.load"
            assert loaded["target"] == "whole_spacecraft"
            assert loaded["parameters"] == {"schedule": [[5, 1], [30, 2], [45, 3]]}
            page.evaluate("""() => window.__timelineUi.publishFrame({
                t: 0.5,
                values: {
                    'mission.timeline.status': 1,
                    'mission.timeline.completed_steps': 0,
                    'mission.timeline.remaining_steps': 3,
                    'mission.timeline.total_steps': 3,
                },
            })""")
            assert "时间线已装载" in page.locator("[data-command-effect]").inner_text()

            for expected_count, (action, status, label) in enumerate([
                ("start", 2, "时间线运行中"),
                ("pause", 3, "时间线已暂停"),
                ("resume", 2, "时间线运行中"),
                ("cancel", 5, "时间线已取消"),
            ], start=2):
                page.locator("button.live-open-command").click()
                operation.select_option("mission.timeline.control.set")
                dialog.locator('[name="action"]').select_option(action)
                dialog.locator('button[type="submit"]').click()
                page.wait_for_function(f"window.__timelineCommands.length === {expected_count}")
                sent = page.evaluate("window.__timelineCommands[window.__timelineCommands.length - 1]")
                assert sent["operation"] == "mission.timeline.control.set"
                assert sent["parameters"] == {"action": action}
                page.evaluate("""(status) => window.__timelineUi.publishFrame({
                    t: 0.5,
                    values: {
                        'mission.timeline.status': status,
                        'mission.timeline.completed_steps': 1,
                        'mission.timeline.remaining_steps': status === 5 ? 0 : 2,
                        'mission.timeline.total_steps': 3,
                    },
                })""", status)
                assert label in page.locator("[data-command-effect]").inner_text()
            assert failures == []
        finally:
            browser.close()


def test_simplified_monitor_operator_catalog_and_baseline_remote_feedback(tmp_path, monkeypatch):
    """Chromium protocol/UI coverage, not a substitute for native physics."""
    import math

    monkeypatch.setenv("SAT_SIM_INTERACTIVE_ENABLED", "1")
    playwright_module = pytest.importorskip("playwright.sync_api")
    app = create_app(
        artifacts_root=tmp_path / "artifacts",
        runs_root=tmp_path / "runs",
        embedded_worker=False,
        auth_mode="disabled",
    )
    with TestClient(app) as client, playwright_module.sync_playwright() as p:
        catalogue = client.get("/interactive/commands/catalog")
        assert catalogue.status_code == 200
        operator = {
            entry["operation"]: entry
            for entry in catalogue.json()["commands"]
            if entry["required_role"] == "operator"
        }
        assert len(operator) == 51
        operator.pop("wheel.torque.set")
        browser = p.chromium.launch(
            headless=True,
            executable_path=os.environ.get("SAT_SIM_BROWSER_EXECUTABLE"),
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_page(locale="zh-CN")
            failures = []
            page.on("pageerror", lambda exc: failures.append(str(exc)))
            page.set_content("<main id='r1-baseline-scene'></main>")
            for path in ("/assets/live-scenes.js", "/assets/live-object-view.js"):
                script = client.get(path)
                assert script.status_code == 200
                page.add_script_tag(content=script.text)
            page.evaluate("""() => {
                const controller = new AbortController();
                window.__r1BaselineCommands = [];
                Object.defineProperty(window.crypto, 'randomUUID', {
                    value: () => 'r1-baseline-' + (window.__r1BaselineCommands.length + 1),
                    configurable: true,
                });
                window.__r1BaselineValues = {
                    'mission.mode_code': 0,
                    'propulsion.enabled': 1,
                    'eps.pdu.adcs_limit_w': 50,
                    'mission.timeline.status': 0,
                    'adcs.actuator.primary_code': 1,
                    'comm.radio.station_count': 2,
                    'comm.radio.requested_station': 0,
                        'comm.data_queue.selection_available': 2,
                        'comm.data_queue.routing_override': 0,
                        'comm.storage.partition_1.read_enabled': 1,
                        'eps.pdu.shed_order_code': 4321,
                        'payload.sensor.sequence.status_code': 0,
                        'comm.storage.partition_1.range_limit_bits': null,
                        'comm.antenna.mount.tracking': false,
                        'propulsion.fuel_tank.feed_open': 1,
                    'adcs.sensor_timing.imu.1.period_s': 0.1,
                    'adcs.sensor_calibration.imu_gyro.1.x': 0,
                    'propulsion.thruster_authorized_0': 1,
                    'eps.solar_tracker.tracking': 1,
                    'eps.battery.terminal_power_w': 0,
                    'eps.power_sink.requested': 1,
                    'eps.pdu.recovery_order_code': 0,
                    'thermal.radiator.electronics.deployable': 1,
                    'payload.instrument.control_mode_code': 0,
                    'payload.sensor.frame_rate_hz': 2,
                    'comm.transmitter.mode_code': 0,
                    'comm.link_budget.carrier_frequency_hz': 2200000000,
                    'comm.transmitter.configured_rf_power_w': 5,
                    'comm.transmitter.installed_rf_power_w': 5,
                    'comm.link_budget.minimum_margin_db': 0,
                    'ground_station.station_1.reception_mode_code': 0,
                    'comm.transmitter.modcod_requested_profile': 0,
                };
                window.__r1BaselineUi = mountLiveCommands(
                    document.querySelector('#r1-baseline-scene'),
                    controller.signal,
                    async (command_id, operation, target, parameters, execute_at_sim_time_s) => {
                        window.__r1BaselineCommands.push({
                            command_id, operation, target, parameters, execute_at_sim_time_s,
                        });
                        return {command_id, sequence: window.__r1BaselineCommands.length,
                            state: 'ACKED', sim_time_s: execute_at_sim_time_s};
                    },
                    async () => ({acks: []}),
                    'r1-baseline-operator-coverage'
                );
                window.__r1BaselineUi.observe({
                    state: 'RUNNING',
                    payload_telecommands_supported: true,
                    telemetry_catalog: [{fields: [...actuatorFields, cmgInstallField, "adcs.cmg.drive_limit_rad_s_0", "adcs.cmg.home_status_0", "adcs.magnetic_bars.drive_limit_am2_0", "adcs.magnetic_unloading.enabled"]}],
                });
                document.body.append(window.__r1BaselineUi.openButton);
                window.__r1BaselineUi.publishFrame({t: 0.5, values: window.__r1BaselineValues});
            }""")
            open_button = page.locator("button.live-open-command")
            dialog = page.locator("dialog.live-command-dialog")
            operation = dialog.locator('select[name="operation"]')
            open_button.click()
            available = operation.locator("option").evaluate_all(
                "(nodes) => nodes.filter(n => !n.hidden && !n.disabled).map(n => n.value)"
            )
            assert set(available) == set(operator)
            assert len(available) == len(operator)
            dialog.locator("[data-close-command]").click()

            cases = [
                ("adcs.target.set", {"attitude_0": "20", "attitude_1": "0", "attitude_2": "0"},
                 {"sigma_rn": [math.tan(math.radians(5)), 0, 0]},
                 {"attitude.truth.quaternion_BN_q0": math.cos(math.radians(10)),
                  "attitude.truth.quaternion_BN_q1": math.sin(math.radians(10)),
                  "attitude.truth.quaternion_BN_q2": 0, "attitude.truth.quaternion_BN_q3": 0},
                 "姿态已到位"),
                ("adcs.actuator.set", {"actuator": "cmg_pyramid"},
                 {"actuator": "cmg_pyramid"}, {"adcs.actuator.primary_code": 2}, "当前主用 · CMG 组"),
                ("eps.load.set", {"load_id": "adcs", "enabled": "off"},
                 {"load_id": "adcs", "enabled": False},
                 {"eps.pdu.adcs_enabled": 0, "eps.loads.adcs_power_w": 0}, "支路未获供电"),
                ("eps.protection.set", {"enabled": "off"},
                 {"enabled": False}, {"label.power_safe_mode_engaged": False, "eps.battery_soc": 0.1},
                 "当前安全保护未触发 · 荷电 10.0%"),
                ("comm_data.generate", {"bits": "1000"}, {"bits": 1000},
                 {"data.storage_bits": 1000, "payload.generated_bps": 2000}, "当前星上存储 1000 bit"),
                ("comm_data.downlink.set", {"enabled": "off"}, {"enabled": False, "rate_bps": 0},
                 {"comm.downlink_rate_bps": 0, "mission.downlink_requested": 0}, "未请求下传"),
                ("comm_data.station.set", {"station": "2"}, {"station": 2},
                 {"comm.radio.requested_station": 2, "comm.radio.selected_station": 2,
                  "comm.downlink_rate_bps": 1000, "comm.cumulative_delivered_bits": 500},
                 "指定 2 号站 · 当前 2 号站 · 下传中"),
                ("comm_data.station.set", {"station": "0"}, {"station": 0},
                 {"comm.radio.requested_station": 0, "comm.radio.selected_station": 1,
                  "comm.downlink_rate_bps": 1000, "comm.cumulative_delivered_bits": 1000},
                 "自动选站 · 当前 1 号站 · 下传中"),
                ("comm_data.queue.set", {"queue": "2"}, {"queue": 2},
                 {"comm.data_queue.requested_queue": 2, "comm.data_queue.active_queue": 2,
                  "comm.data_queue.scheduler_policy": 2}, "当前下传 2 号队列"),
                ("comm_data.queue.set", {"queue": "round_robin"}, {"queue": 0, "scheduler": "round_robin"},
                 {"comm.data_queue.requested_queue": 0, "comm.data_queue.active_queue": 0,
                  "comm.data_queue.scheduler_policy": 1}, "已切换为轮询调度"),
                ("comm_data.queue.set", {"queue": "0"}, {"queue": 0},
                 {"comm.data_queue.requested_queue": 0, "comm.data_queue.active_queue": 0,
                  "comm.data_queue.scheduler_policy": 0}, "已恢复优先级调度"),
                ("comm_data.modcod.set", {"profile": "2"}, {"profile": 2},
                 {"comm.transmitter.modcod_requested_profile": 2, "comm.transmitter.modcod_profile": 2,
                  "comm.downlink_rate_bps": 100000},
                 "固定 QPSK 1/2 · 当前 QPSK 1/2 · 下传中"),
                ("comm_data.modcod.set", {"profile": "0"}, {"profile": 0},
                 {"comm.transmitter.modcod_requested_profile": 0, "comm.transmitter.modcod_profile": 3,
                  "comm.downlink_rate_bps": 150000},
                 "自适应 · 当前 QPSK 3/4 · 下传中"),
                ("payload.observation.set", {"enabled": "on"}, {"enabled": True},
                 {"mission.payload_requested": 1, "payload.active": 1, "payload.generated_bps": 350000},
                 "正在观测 · 实际 350.0 kbit/s"),
                ("payload.data_rate.set", {"rate_bps": "500000"}, {"rate_bps": 500000},
                 {"mission.payload_requested": 1, "payload.active": 1, "payload.generated_bps": 500000},
                 "实际 500.0 kbit/s · 设定 500.0 kbit/s"),
            ]
            for index, (op, inputs, expected, values, effect) in enumerate(cases, 1):
                open_button.click()
                operation.select_option(op)
                for name, value in inputs.items():
                    control = dialog.locator(f'[name="{name}"]')
                    if control.evaluate("(node) => node.tagName") == "SELECT":
                        control.select_option(value)
                    else:
                        control.fill(value)
                dialog.locator('button[type="submit"]').click()
                page.wait_for_function("(count) => window.__r1BaselineCommands.length === count", arg=index)
                dialog.wait_for(state="hidden")
                sent = page.evaluate("window.__r1BaselineCommands.at(-1)")
                assert sent["operation"] == op
                assert sent["target"] == operator[op]["target"]
                assert sent["execute_at_sim_time_s"] == pytest.approx(0.5)
                if op == "adcs.target.set":
                    assert sent["parameters"]["sigma_rn"] == pytest.approx(expected["sigma_rn"], abs=1e-12)
                else:
                    assert sent["parameters"] == expected
                assert "已执行" in page.locator("[data-command-ack]").inner_text()
                if op in ("eps.protection.set", "comm_data.generate"):
                    waiting = (
                        "等待电源保护与荷电遥测" if op == "eps.protection.set" else "等待星上存储遥测"
                    )
                    page.evaluate("""() => window.__r1BaselineUi.publishFrame({
                        t: 0.5, values: window.__r1BaselineValues,
                    })""")
                    assert waiting in page.locator("[data-command-effect]").inner_text()
                page.evaluate("""(values) => window.__r1BaselineUi.publishFrame({
                    t: 0.5, values: {...window.__r1BaselineValues, ...values},
                })""", values)
                assert effect in page.locator("[data-command-effect]").inner_text(), op
            assert failures == []
        finally:
            browser.close()


@pytest.mark.parametrize("catalog_available", [True, False])
def test_command_availability_when_catalog_arrives_after_session(
    tmp_path, monkeypatch, catalog_available,
):
    """Delay real HTTP routing, not product state; no native physics claim."""
    pw = pytest.importorskip("playwright.sync_api")
    monkeypatch.setenv("SAT_SIM_INTERACTIVE_ENABLED", "1")
    monkeypatch.delenv("SAT_SIM_SUPERVISED_NATIVE_RUNTIME", raising=False)
    monkeypatch.setattr("sat_sim.interactive.api.build_persistent_runtime",
                        lambda spec: (UiProtocolDouble(), None))
    app = create_app(artifacts_root=tmp_path/"api", runs_root=tmp_path/"runs",
                     embedded_worker=False, auth_mode="disabled")
    with TestClient(app) as client, pw.sync_playwright() as p:
        created = client.post("/interactive/continuous/sessions", json={
            "session_id": "late-catalog", "quantum_s": .2, "rate": 1.,
            "paced": True, "initial_horizon_s": 60.,
        })
        assert created.status_code == 201, created.text
        browser = p.chromium.launch(headless=True,
            executable_path=os.environ.get("SAT_SIM_BROWSER_EXECUTABLE"))
        try:
            page = browser.new_page(viewport={"width": 1600, "height": 1050})
            page.on("dialog", lambda dialog: dialog.accept())
            held = []
            held_commands = []
            delay_catalog = False
            def proxy(route):
                request = route.request
                url = urlsplit(request.url)
                if delay_catalog and url.path == "/interactive/commands/catalog":
                    held.append(route)
                    return
                if request.method == "POST" and url.path.endswith("/commands"):
                    held_commands.append(route)
                    return
                response = client.request(request.method, url.path+("?"+url.query if url.query else ""),
                    content=request.post_data_buffer,
                    headers={k:v for k,v in request.headers.items() if k in ("content-type", "accept")})
                route.fulfill(status=response.status_code, body=response.content,
                    headers={"content-type": response.headers.get("content-type", "application/json")})
            page.route("https://workbench.test/**", proxy)
            page.goto("https://workbench.test/", wait_until="domcontentloaded")
            # Enter the retained engineering workspace through the visible wizard action;
            # the guided shell intentionally hides the legacy sidebar in realtime mode.
            page.locator("#wizardAdvancedBtn").click()
            page.locator("#continuousNavButton:not(.hidden)").wait_for(state="attached", timeout=30000)
            _reveal_with_keyboard(page, "#continuousNavButton", "late-catalog-navigation", tmp_path, [])
            page.locator("#continuousNavButton").wait_for(state="visible", timeout=30000)
            delay_catalog = True
            page.locator("#continuousNavButton").click(timeout=30000)
            page.wait_for_function("() => document.querySelector('#continuousState').dataset.state === 'READY'")
            assert held, "Catalogue request must still be pending after READY rendering"
            # READY must not override a pending/unavailable command catalogue.
            assert page.locator("#continuousCommandSubmit").is_disabled()
            if catalog_available:
                response = client.get("/interactive/commands/catalog")
                held.pop().fulfill(status=200, body=response.content,
                                   headers={"content-type": "application/json"})
                pw.expect(page.locator("#continuousCommandSubmit")).to_be_enabled()
                page.locator("#continuousExecuteAt").fill("0")
                page.locator("#continuousCommandSubmit").click()
                pw.expect(page.locator("#continuousCommandSubmit")).to_be_disabled()
                assert len(held_commands) == 1
                page.locator("#continuousOperation").select_option("eps.load.set")
                # Changing fields cannot re-enable a command still in flight.
                assert page.locator("#continuousCommandSubmit").is_disabled()
                pending = held_commands.pop()
                request = pending.request
                response = client.post(urlsplit(request.url).path,
                    content=request.post_data_buffer, headers={"content-type":"application/json"})
                pending.fulfill(status=response.status_code, body=response.content,
                                headers={"content-type":"application/json"})
                pw.expect(page.locator("#continuousCommandSubmit")).to_be_enabled()
                page.locator("[data-continuous-action='stop']").click()
                page.wait_for_function("() => document.querySelector('#continuousState').dataset.state === 'COMPLETED'")
                page.locator("#continuousOperation").select_option("eps.load.set")
                assert page.locator("#continuousCommandSubmit").is_disabled()
            else:
                held.pop().fulfill(status=503, body='{"detail":"catalog unavailable"}',
                                   headers={"content-type": "application/json"})
                pw.expect(page.locator("#continuousCommandCatalogStatus")).to_contain_text("遥控目录不可用")
                page.locator("#continuousOperation").select_option("adcs.target.set")
                assert page.locator("#continuousCommandSubmit").is_disabled()
        finally:
            browser.close()


def test_fourth_wheel_catalog_does_not_enable_unobserved_channel(tmp_path, monkeypatch):
    """A configured channel is not a measurement; delay its first HTTP response."""
    pw = pytest.importorskip("playwright.sync_api")
    monkeypatch.setenv("SAT_SIM_INTERACTIVE_ENABLED", "1")
    monkeypatch.delenv("SAT_SIM_SUPERVISED_NATIVE_RUNTIME", raising=False)
    monkeypatch.setattr("sat_sim.interactive.api.build_persistent_runtime",
                        lambda spec: (UiProtocolDouble(rw4=True), None))
    app = create_app(artifacts_root=tmp_path/"api", runs_root=tmp_path/"runs",
                     embedded_worker=False, auth_mode="disabled")
    with TestClient(app) as client, pw.sync_playwright() as p:
        created = client.post("/interactive/continuous/sessions", json={
            "session_id":"rw4-before-tm", "quantum_s":.2, "rate":1., "paced":True,
            "initial_horizon_s":60., "initial_configuration":{"adcs":{"rw_configuration":"pyramid_4"}},
        })
        assert created.status_code == 201, created.text
        browser = p.chromium.launch(headless=True,
            executable_path=os.environ.get("SAT_SIM_BROWSER_EXECUTABLE"))
        try:
            page = browser.new_page(viewport={"width":1600,"height":1050})
            page.on("dialog", lambda dialog: dialog.accept())
            pending = []
            hold_telemetry = True
            def proxy(route):
                request = route.request; url = urlsplit(request.url)
                if hold_telemetry and "/rw4-before-tm/telemetry/" in url.path:
                    pending.append(route); return
                response = client.request(request.method,url.path+("?"+url.query if url.query else ""),
                    content=request.post_data_buffer,headers={"content-type":"application/json"})
                route.fulfill(status=response.status_code,body=response.content,
                              headers={"content-type":response.headers.get("content-type","application/json")})
            page.route("https://workbench.test/**",proxy)
            page.goto("https://workbench.test/",wait_until="domcontentloaded")
            page.locator("#wizardAdvancedBtn").click()
            page.locator("#continuousNavButton:not(.hidden)").wait_for(state="attached", timeout=30000)
            _reveal_with_keyboard(page, "#continuousNavButton", "fourth-wheel-navigation", tmp_path, [])
            page.locator("#continuousNavButton").click(timeout=30000)
            page.wait_for_function("() => document.querySelector('#continuousStream').options.length > 0")
            # Contract has arrived, but no frame has reached this page yet.
            assert page.locator("#continuousRw4SignalOption").evaluate("el => el.disabled")
            assert pending
            hold_telemetry = False
            for route in pending:
                url=urlsplit(route.request.url)
                response=client.get(url.path+("?"+url.query if url.query else ""))
                route.fulfill(status=response.status_code,body=response.content,
                              headers={"content-type":"application/json"})
            page.wait_for_function("() => document.querySelector('#continuousState').dataset.state === 'READY'")
            assert page.locator("#continuousRw4SignalOption").evaluate("el => el.disabled")
            page.locator("#continuousStartBtn").click()
            page.wait_for_function("() => !document.querySelector('#continuousRw4SignalOption').disabled")
            page.locator("#continuousSignal").select_option("adcs.rw.speed_rad_s_3")
            assert page.locator("#continuousSignal").input_value() == "adcs.rw.speed_rad_s_3"
            page.locator("[data-continuous-action='stop']").click()
            page.wait_for_function("() => document.querySelector('#continuousState').dataset.state === 'COMPLETED'")
        finally:
            browser.close()
