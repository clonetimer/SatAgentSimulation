"""Run against a V5 paired momentum ZIP served by the actual workbench."""

import json
import os
import zipfile
from urllib.parse import parse_qs, urlparse

import numpy as np
import pytest

from scripts.validate_v5_momentum import dyn, quat, audit


def number(text):
    return float(text.replace("−", "-"))


@pytest.mark.skipif(
    not os.environ.get("SAT_SIM_MOMENTUM_URL"),
    reason="needs a paired continuous maneuver on a live V5 workbench",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_momentum_comparison_and_frame_clock(width, tmp_path):
    from playwright.sync_api import sync_playwright, expect

    url = os.environ["SAT_SIM_MOMENTUM_URL"]
    params = parse_qs(urlparse(url).query)
    seed = int(params["sample"][0])
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=940))
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_default_timeout(20000)
        page.goto(url)
        el = page.locator
        el("#acBodies").wait_for()
        assert el("#acAgainst").input_value() == "paired"
        assert el("#acSample").input_value() == str(seed)
        with page.expect_download() as event:
            el("#download").click()
        path = tmp_path / event.value.suggested_filename
        event.value.save_as(path)
        assert path.name == "v5-momentum-" + params["archive"][0] + ".zip"
        with zipfile.ZipFile(path) as z:
            data = json.loads(z.read("summary.json"))
            sides = [
                json.loads(z.read(f"{seed}/{branch}.json"))["frames"]
                for branch in ("learned", "cmg_learned")
            ]
        if width == 1440:
            audit(path)
        m = data["mission"]
        completed = [c for c in data["cases"] if c["seed"] == seed][0]
        switches = [i for i, f in enumerate(sides[1]) if f["cmg_switch"]]
        assert len(switches) >= 2
        sample_s = m["sample_s"]

        def verify(i):
            assert el("#acTime").inner_text() == f"{i * sample_s:.1f} s"
            assert el("#acMoment").input_value() == str(i)
            angle = el("#acAngleText span").all_inner_texts()
            for side, v in zip(sides, angle, strict=True):
                if i >= len(side):
                    assert v == "—"
                else:
                    assert number(v) == pytest.approx(
                        side[i]["error_deg"], abs=0.000051
                    )
            assert float(el("#acAngle line").get_attribute("x1")) == pytest.approx(
                float(el("#acSeries line").get_attribute("x1"))
            )
            assert el("#acLeg").input_value() == str(sides[1][i]["stage"])

        def fits():
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            assert not page.evaluate(
                """() => Array.from(document.querySelectorAll('#acReport button,#acReplay button,#acTargets input,#acSequence select')).some(e=>e.offsetWidth && e.scrollWidth > e.clientWidth+2)"""
            )

        if len(data["cases"]) > 1:
            el("#acScope").select_option("case")
        else:
            assert el("#acScope").is_hidden() and el("#acScope").input_value() == "case"
        el("#acSignal").select_option("drive")
        el("#acMoment").press("Home")
        verify(0)
        assert "保持期剩 10 s" in el("#acMode").inner_text()
        assert el("#acSeriesText span").all_inner_texts() == ["—", "—"]
        assert el("#acBefore").is_disabled()
        el("#acAfter").click()
        verify(switches[0])
        assert "≥ 25°" in el("#acMode").inner_text()
        assert "CMG 接管" in el("#acSwitch").inner_text()
        el("#acNext").click()
        i = switches[0] + 1
        verify(i)
        values = el("#acSeriesText span").all_inner_texts()
        # Use total inertial angular impulse, independent of JS reaction code.
        for seq, value in zip(sides, values, strict=True):
            f = seq[i - 1 : i + 1]
            rotor = np.array(
                [
                    np.add(r["wheel_rad_s"], r["omega_rad_s"]) * m["wheel_inertia"]
                    + np.array(r.get("cmg_total_h_nms", [0] * 3))
                    for r in f
                ]
            )
            momentum = dyn.rotate(
                quat(np.array([r["sigma_bn"] for r in f])), rotor, True
            )
            expected = np.linalg.norm(momentum[1] - momentum[0]) / sample_s
            assert number(value) == pytest.approx(expected, abs=5.1e-5)

        def check_devices(i):
            verify(i)
            panels = el("#acBodies .acHardware")
            assert panels.count() == 2
            for idx, frames in enumerate(sides):
                frame = frames[i]
                panel = panels.nth(idx)
                assert panel.is_visible()
                rpm = np.array(frame["wheel_rad_s"]) * 30 / np.pi
                bars = panel.locator(".acRpmFill")
                assert panel.locator(".acRpmValue").all_inner_texts() == [
                    str(round(v))
                    if abs(v) < m["spacecraft"]["maxWheelSpeed"] - 1
                    else f"{v:.2f}"
                    for v in rpm
                ]
                for j, v in enumerate(rpm):
                    pos, extent = bars.nth(j).evaluate(
                        "e=>[parseFloat(e.style.left),parseFloat(e.style.width)]"
                    )
                    scale = 50 * v / m["spacecraft"]["maxWheelSpeed"]
                    assert pos == pytest.approx(50 + min(0, scale), abs=0.0002)
                    assert extent == pytest.approx(abs(scale), abs=0.0002)
                if not idx:
                    assert panel.locator(".acNoCluster").is_visible()
                    assert panel.locator(".acGimbals").is_hidden()
                    continue
                dials = panel.locator(".acDial")
                assert panel.locator(".acGimbals").is_visible()
                assert dials.count() == 4
                for j, angle in enumerate(frame["cmg_angle_rad"]):
                    css_angle = dials.nth(j).evaluate(
                        "e=>parseFloat(e.style.getPropertyValue('--angle'))"
                    )
                    assert css_angle == pytest.approx(-angle, abs=1e-12)
                    label = (
                        panel.locator(".acGimbal").nth(j).get_attribute("aria-label")
                    )
                    assert f"{frame['cmg_rate_rad_s'][j]:.4f} rad/s" in label

        el("#acView button").last.click()
        assert el("#acPpo").is_hidden()
        check_devices(i)
        fits()
        page.reload()
        el("#acBodies").wait_for()
        check_devices(i)
        el("#acPrev").click()
        check_devices(i - 1)
        el("#acView button").first.click()
        assert el("#acPpo").is_visible()
        assert not el("#acBodies .acHardware").last.is_visible()
        verify(i - 1)
        el("#acAfter").click()
        verify(switches[1])
        assert "飞轮接回" in el("#acSwitch").inner_text()
        assert "≤ 5°" in el("#acMode").inner_text()
        el("#acBefore").click()
        verify(switches[0])
        el("#acSignal").select_option("cmgTorque")
        assert el("#acSeriesText span").first.inner_text() == "—"
        assert el("#acSeries circle").first.is_hidden()
        assert number(el("#acSeriesText span").last.inner_text()) == pytest.approx(
            np.linalg.norm(sides[1][switches[0]]["cmg_torque_nm"]), abs=0.000051
        )
        el("#acLeg").select_option("1")
        j = m["timeline"][1]["start"] * 8
        verify(j + 1)
        el("#acPrev").click()
        verify(j)
        el("#acNext").click()
        verify(j + 1)
        count = el("#acStats tr").first.locator("td").all_inner_texts()
        assert count[-2:] == [
            f"{completed[k]['passed']} / {completed[k]['leg_count']}"
            for k in ("learned", "cmg_learned")
        ]
        el("#acPlay").click()
        expect(el("#acMoment")).not_to_have_value(str(j + 1))
        el("#acPlay").click()
        at = int(el("#acMoment").input_value())
        verify(at)
        page.reload()
        el("#acBodies").wait_for()
        verify(at)
        assert el("#acSignal").input_value() == "cmgTorque"
        assert el("#acScope").input_value() == "case"
        fits()
        if el("#acExpand").is_visible():
            el("#acExpand").click()
        for pane in (
            "acTargetSetup",
            "acUncertainty",
            "acRepeatSequence",
            "acDriveDetails",
            "acLegDetails",
        ):
            el("#" + pane + " summary").click()
        fits()
        el("#acLegStats button").first.click()
        verify(1)
        el("#acAgainst").select_option("projected")
        el("#acBodies").wait_for()
        assert el("#acHandovers").is_hidden()
        assert not el("#acActuationNote").is_visible()
        el("#acAgainst").select_option("cmg_projected")
        el("#acBodies").wait_for()
        assert el("#acHandovers").is_visible()
        assert "PPO" in el("#acBodies strong").last.inner_text()
        fits()
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.environ.get("SAT_SIM_CMG_SINGLE_URL"),
    reason="needs a V5 workbench with a saved paired slew",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_large_slew_example_opens_only_the_form_and_allows_archive_selection(width):
    from playwright.sync_api import expect, sync_playwright

    archived = os.environ["SAT_SIM_CMG_SINGLE_URL"]
    original = parse_qs(urlparse(archived).query)["archive"][0]
    example = archived.split("?")[0] + "?example=cmg-slew"
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=900))
        errors, posts = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on(
            "request", lambda r: posts.append(r.url) if r.method == "POST" else None
        )
        page.set_default_timeout(20000)
        el = page.locator
        page.goto(example)
        el("#train:enabled").wait_for()
        assert el("#task").input_value() == "momentum"
        assert el("#result").is_hidden() and el("#history").input_value() == ""
        assert el("#acTargets").is_visible()
        assert [x.input_value() for x in el("#acTargets input").all()] == [
            "0",
            "0",
            "150",
        ]
        assert [
            el("#" + key).input_value()
            for key in [
                "episodes",
                "steps",
                "seed",
                "acFirstWheel",
                "acActuators",
                "acTrainingLaw",
            ]
        ] == ["12", "45", "5105", "normal", "adaptive", "rods"]
        assert el("#setup").evaluate("form=>form.checkValidity()")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        el("#history").select_option(original)
        el("#acBodies").wait_for()
        expect(el("#acWheel")).to_have_value("preloaded")
        assert "example=" not in page.url
        assert parse_qs(urlparse(page.url).query)["archive"] == [original]
        assert not errors and not posts
        browser.close()


@pytest.mark.skipif(
    not os.environ.get("SAT_SIM_CMG_SINGLE_URL"),
    reason="needs a one-target CMG archive",
)
@pytest.mark.parametrize("width", [1440, 320])
def test_single_goal_entry_and_window_budget(width):
    from playwright.sync_api import expect, sync_playwright

    url = os.environ["SAT_SIM_CMG_SINGLE_URL"]
    # Dedicated fixture is the 150-degree, high-preload, 180 s yaw trial.
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=856))
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_default_timeout(15000)
        page.goto(url)
        el = page.locator
        el("#acBodies").wait_for()
        assert "单次机动" in el("#acTitle").inner_text()
        assert "150°" in el("#acGoal").inner_text()
        assert "联合下限约" in el("#acLegStatus").inner_text()
        assert el("#acLeg").is_hidden()
        assert el("#acLegStatus").is_visible()
        assert "独立复评 3 组" in el("#summary").inner_text()
        assert "窗口不足" in el("#acLegStats").text_content()
        assert "X 轴下限" in el("#acLegStats").text_content()
        assert el("#acAfter").is_enabled()
        el("#acAfter").click()
        assert "CMG 接管" in el("#acSwitch").inner_text()
        assert el("#acAfter").is_disabled()
        el("#acRepeatSequence summary").click()
        assert el("#acRepeatDrive").input_value() == "adaptive"
        el("#acGovernor").select_option("off")
        assert el("#acRepeatDrive").input_value() == "pair"
        el("#acRepeatDrive").select_option("adaptive")
        assert el("#acGovernor").input_value() == "on"
        if el("#acExpand").is_visible():
            el("#acExpand").click()
        if not el("#acActuators").is_visible():
            el("#acTargetSetup summary").click()
        el("#seed").fill("251234")
        el("#acFirstWheel").select_option("preloaded")
        el("#acActuators").select_option("adaptive")
        el("#steps").select_option("45")
        expect(el("#acWindow")).to_contain_text("490 秒")
        expect(el("#acWindow")).to_contain_text("329 秒")
        assert el("#steps").evaluate("s=>s.validity.valid")
        el("#steps").select_option("150")
        expect(el("#acWindow")).to_be_hidden()
        for _ in range(3):
            el("#acAdd").click()
        assert not el("#steps").evaluate("s=>s.validity.valid")
        expect(el("#acWindow")).to_contain_text("1800 秒")
        el("#acTargets button").last.click()
        assert el("#steps").evaluate("s=>s.validity.valid")
        el("#acAdd").click()
        el("#task").select_option("robust_attitude")
        assert el("#steps").evaluate("s=>s.validity.valid")
        if not el("#acRoll").is_visible():
            el("#acTargetSetup summary").click()
        for k, v in [("acRoll", "101"), ("acPitch", "9.25"), ("acYaw", "-6.5")]:
            el("#" + k).fill(v)
        el("#steps").select_option("60")
        el("#acCompareDrive").click()
        assert el("#task").input_value() == "momentum"
        assert [float(x.input_value()) for x in el("#acTargets input").all()] == [
            101.0,
            9.25,
            -6.5,
        ]
        assert el("#acActuators").input_value() == "adaptive"
        assert el("#steps").input_value() == "60"
        assert el("#acTargets button").is_disabled()
        el("#acAdd").click()
        assert el("#acTargets fieldset").count() == 2
        el("#acTargets button").last.click()
        assert el("#acTargets fieldset").count() == 1
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.environ.get("SAT_SIM_CMG_TRANSFER_URL"),
    reason="needs a V5 frozen multi-axis evaluation with different training targets",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_reference_editor_separates_policy_and_closed_loop_targets(width):
    from playwright.sync_api import sync_playwright, expect

    url = os.environ["SAT_SIM_CMG_TRANSFER_URL"]
    args = parse_qs(urlparse(url).query)
    ident = args["archive"][0]
    seed = int(args["sample"][0])
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=900))
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_default_timeout(20000)
        el = page.locator
        # A large trace can arrive after the user has already picked a view.
        # Delay its real response without modifying the archive or payload.
        held = []
        page.route(
            f"**/momentum/{seed}/cmg_learned", lambda route: held.append(route), times=1
        )
        with (
            page.expect_response(
                lambda r: r.url.endswith("/archives/" + ident)
            ) as event,
            page.expect_response(
                lambda r: r.url.endswith(f"/{seed}/cmg_learned")
            ) as raw,
        ):
            page.goto(url)
            el("#acFetch").wait_for()
            view = el("#acView button")
            view.first.click()
            before_load = view.first.get_attribute("aria-pressed")
            view.last.click()
            after_click = view.last.get_attribute("aria-pressed")
            held[0].continue_()
        data = event.value.json()
        frames = raw.value.json()["frames"]
        assert before_load == after_click == "true"
        m = data["mission"]
        el("#acBodies").wait_for()
        expect(el("#acBodies .acHardware").last).to_be_visible()
        expect(el("#history")).to_have_value(ident)
        assert "新目标复评" in el("#history option:checked").text_content()
        assert "新目标复评" in el("#acScenario").inner_text()
        assert data["target_source"] == "custom"
        expect(el("#acOrigin")).to_have_attribute(
            "href", "?archive=" + data["policy_source"]
        )
        if width == 1440:
            with page.expect_popup() as event:
                el("#acOrigin").click()
            origin = event.value
            expect(origin.locator("#history")).to_have_value(
                data["policy_source"], timeout=18000
            )
            expect(origin.locator("#acGoalSource")).to_have_value("training")
            assert not origin.locator("#acOrigin").count()
            origin.close()

        def values(selector):
            return [float(x.input_value()) for x in el(selector + " input").all()]

        assert values("#acTargets") == sum(data["policy"]["mission"]["targets_deg"], [])
        assert values("#acRepeatTargets") == sum(m["targets_deg"], [])
        assert values("#acTargets") != values("#acRepeatTargets")
        assert el("#acGoalSource").input_value() == "custom"
        i = int(el("#acMoment").input_value())
        assert number(el("#acAngleText span").last.inner_text()) == pytest.approx(
            frames[i]["error_deg"], abs=0.000051
        )
        assert el("#acLeg").input_value() == str(frames[i]["stage"])
        step = m["leg_steps"] * 4
        el("#acRepeatSequence summary").click()
        expect(el("#acRepeatTime")).to_contain_text(str(m["duration_s"]) + " 秒")

        def fits():
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            assert not page.evaluate(
                """() => [...document.querySelectorAll('#repeat select,#repeat input,#repeat button')].some(e=>e.offsetWidth && e.scrollWidth>e.clientWidth+2)"""
            )

        fits()
        el("#acCycles").fill("1")
        el("#acRest").fill("0")
        while el("#acRepeatTargets fieldset").count() < 6:
            el("#acRepeatAdd").click()
        assert el("#acRepeatAdd").is_disabled()
        expect(el("#acRepeatTime")).to_contain_text(str(step * 6) + " 秒")
        el("#acCycles").fill("16")
        el("#acLegSteps").select_option("225")
        expect(el("#acOverTime")).to_contain_text("4 小时")
        assert not el("#repeat").evaluate("f=>f.checkValidity()")
        el("#acCycles").fill("1")
        el("#newSeed").fill("41,42,43,44,45,46")
        expect(el("#acOverTime")).to_contain_text("8 小时")
        el("#newSeed").fill("41001")
        expect(el("#acOverTime")).to_be_hidden()
        el("#acLegSteps").select_option(str(m["leg_steps"]))
        for _ in range(5):
            el("#acRepeatTargets button").last.click()
        expect(el("#acRepeatTargets button")).to_be_disabled()
        expect(el("#acRepeatTime")).to_contain_text(str(step) + " 秒")
        field = el("#acRepeatTargets input").nth(1)
        field.fill("101")
        assert not el("#repeat").evaluate("f=>f.checkValidity()")
        el("#acGoalSource").select_option("training")
        assert field.is_disabled() and not field.is_visible()
        expect(el("#acRepeatTime")).to_contain_text(
            str(step * len(data["policy"]["mission"]["targets_deg"])) + " 秒"
        )
        assert el("#repeat").evaluate("f=>f.checkValidity()")
        el("#acGoalSource").select_option("custom")
        assert field.input_value() == "101" and field.is_enabled()
        # Native selects with ellipsis report their box width even for
        # clipped labels. Give the selected text and the arrow enough room.
        assert el("#acRepeatDrive").evaluate("""s=>{
          const c=getComputedStyle(s),ctx=document.createElement('canvas').getContext('2d');
          ctx.font=c.fontSize+' '+c.fontFamily;
          return ctx.measureText(s.selectedOptions[0].text).width+parseFloat(c.paddingLeft)+22 <= s.clientWidth
        }""")
        for x, v in zip(
            el("#acRepeatTargets input").all(), ["0", "0", "150"], strict=True
        ):
            x.fill(v)
        el("#acLegSteps").select_option("45")
        el("#acWheel").select_option("preloaded")
        el("#newSeed").fill("251234，251235,251236")
        el("#acRepeatDrive").select_option("reserve")
        expect(el("#acRepeatWarning")).to_contain_text("纯飞轮 3/3")
        expect(el("#acRepeatWarning")).to_contain_text("加装 CMG 3/3")
        assert el("#repeat").evaluate("f=>f.checkValidity()")
        el("#acRepeatDrive").select_option("wheels")
        expect(el("#acRepeatWarning")).to_contain_text("纯飞轮 3/3")
        expect(el("#acRepeatWarning")).not_to_contain_text("加装 CMG")
        el("#acWheel").select_option("normal")
        expect(el("#acRepeatWarning")).to_be_hidden()
        fits()
        field.fill("-89.5")
        assert el("#repeat").evaluate("f=>f.checkValidity()")
        fits()
        assert int(el("#acMoment").input_value()) == i
        page.reload()
        el("#acBodies").wait_for()
        assert values("#acRepeatTargets") == sum(m["targets_deg"], [])
        assert int(el("#acMoment").input_value()) == i
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.environ.get("SAT_SIM_CMG_JOINT_URL"),
    reason="needs a joint magnetic and wheel allocation archive",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_frozen_joint_compare_and_pair_selection(width):
    from playwright.sync_api import sync_playwright, expect

    url = os.environ["SAT_SIM_CMG_JOINT_URL"]
    params = parse_qs(urlparse(url).query)
    seed = int(params["sample"][0])
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=895))
        page.set_default_timeout(18000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on(
            "response",
            lambda r: (
                errors.append((r.status, r.url))
                if r.status >= 400 and "/learning-v5" in r.url
                else None
            ),
        )
        with page.expect_response(
            lambda r: r.url.endswith(f"/{seed}/cmg_joint")
        ) as event:
            page.goto(url)
        raw = event.value.json()
        el = page.locator
        el("#acBodies").wait_for()
        assert el("#acTrainingLaw").input_value() == "joint"
        assert el("#acAgainst").input_value() == "allocation"
        assert el("#acSignal").input_value() == "cmgShare"
        for _ in range(3):
            i = int(el("#acMoment").input_value())
            assert raw["frames"][i]["cmg_active"]
            left, right = map(number, el("#acSeriesText span").all_inner_texts())
            assert left == 100
            assert right == pytest.approx(
                raw["actions"][(i - 1) // 8]["wheel_share"] * 100, abs=5.1e-5
            )
            el("#acNext").click()
        at = el("#acMoment").input_value()
        el("#acAgainst").select_option("eco")
        expect(el("#acBodies strong").first).to_contain_text("节能规则")
        assert el("#acMoment").input_value() == at
        assert number(el("#acSeriesText span").first.inner_text()) == 0
        page.reload()
        el("#acBodies").wait_for()
        assert (
            el("#acAgainst").input_value() == "eco"
            and el("#acMoment").input_value() == at
        )
        el("#acTelemetry summary").click()
        assert "飞轮增速权重" in el("#acRaw").inner_text()
        el("#acDriveDetails summary").click()
        frames = raw["frames"]
        minimum = min(
            (f["cmg_steering_margin"], i)
            for i, f in enumerate(frames)
            if f["cmg_active"]
        )
        el("#acDriveStats tr", has_text="主用期最小奇异值").locator(
            "td button"
        ).last.click()
        assert el("#acSignal").input_value() == "cmgMargin"
        assert el("#acMoment").input_value() == str(minimum[1])
        assert el("#acTime").inner_text() == f"{frames[minimum[1]]['seconds']:.1f} s"
        assert number(el("#acSeriesText span").last.inner_text()) == pytest.approx(
            minimum[0], abs=5.1e-5
        )
        el("#acStats tr", has_text="最低荷电状态").locator("td button").last.click()
        assert el("#acSignal").input_value() == "soc"
        assert el("#acMoment").input_value() == str(
            min(range(len(frames)), key=lambda i: frames[i]["soc"])
        )
        el("#acSignal").select_option("cmgShare")
        el("#acAgainst").select_option("projected")
        el("#acBodies").wait_for()
        assert (
            el("#acSignal").input_value() == "momentum"
            and el("#acShareSignal").is_disabled()
        )
        assert "CMG" not in el("#acScenario").inner_text()
        if el("#acExpand").is_visible():
            el("#acExpand").click()
        if not el("#acActuators").is_visible():
            el("#acTargetSetup summary").click()
        el("#acActuators").select_option("wheels")
        assert el("#acTrainingLaw").is_hidden() and el("#acTrainingLaw").is_disabled()
        el("#acActuators").select_option("adaptive")
        assert el("#acTrainingLaw").is_visible() and el("#acTrainingLaw").is_enabled()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_ANGLES_URL"),
    reason="requires the six-target wraparound evaluation",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_target_rotation_and_no_spurious_handover(width):
    from playwright.sync_api import sync_playwright, expect

    url = os.environ["SAT_SIM_CMG_ANGLES_URL"]
    seed = int(parse_qs(urlparse(url).query)["sample"][0])
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=900))
        el = page.locator
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        with page.expect_response(
            lambda r: r.url.endswith(f"/{seed}/cmg_learned")
        ) as event:
            page.goto(url)
        frames = event.value.json()["frames"]
        el("#acBodies").wait_for()
        for index, degrees, switch in [
            (1, 1, False),
            (2, 179, True),
            (3, 89, True),
            (4, 2, False),
            (5, 91, True),
        ]:
            el("#acLeg").select_option(str(index))
            expect(el("#acLegStatus")).to_contain_text(f"目标间转角 {degrees}°")
            j = 360 * index + 1
            assert int(el("#acMoment").input_value()) == j
            assert frames[j]["cmg_active"] is switch
            assert abs(frames[j]["measured_error_deg"] - degrees) < 0.2
            if not switch:
                assert not any(f["cmg_active"] for f in frames[j : j + 360])
                assert "达到 25° 用 CMG" in el("#acMode").inner_text()
            else:
                assert "CMG 接管" in el("#acSwitch").inner_text()
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        el("#acLeg").select_option("0")
        assert "目标间转角" not in el("#acLegStatus").inner_text()
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_TRANSFER_URL"),
    reason="requires a multi-seed CMG transfer with a missed dwell",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_missed_slew_drills_from_batch_to_last_actual_sample(width):
    from playwright.sync_api import sync_playwright, expect

    url = os.environ["SAT_SIM_CMG_TRANSFER_URL"]
    first = int(parse_qs(urlparse(url).query)["sample"][0])
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=900))
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.set_default_timeout(12000)
        el = page.locator
        with page.expect_response(
            lambda r: r.url.endswith(f"/{first}/learned")
        ) as event:
            page.goto(url)
        frames = event.value.json()["frames"]
        el("#acBodies").wait_for()
        el("#acSample").select_option(index=2)
        el("#acBodies").wait_for()
        assert el("#acSample").input_value() != str(first)
        el("#acScope").select_option("batch")
        missed = el("#acStats tr").first.locator("button")
        expect(missed).to_have_count(1)
        missed.click()
        el("#acBodies").wait_for()
        expect(el("#acSample")).to_have_value(str(first))
        expect(el("#acScope")).to_have_value("case")
        expect(el("#acSignal")).to_have_value("rate")

        def check_end(stage):
            i = max(j for j, f in enumerate(frames) if f["stage"] == stage)
            prior = max(j for j in range(i) if not frames[j]["inside"])
            held = frames[i]["seconds"] - frames[prior + 1]["seconds"]
            assert 0 < held < 20 and frames[i]["inside"]
            expect(el("#acMoment")).to_have_value(str(i))
            expect(el("#acLeg")).to_have_value(str(stage))
            expect(el("#acFixedState")).to_contain_text(f"{held:.1f}/20 s")
            assert number(el("#acSeriesText span").first.inner_text()) == pytest.approx(
                frames[i]["rate_dps"], abs=0.000051
            )
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")

        check_end(0)
        expect(el("#acFixedState")).to_be_in_viewport()
        expect(el("#acTime")).to_be_in_viewport()
        missed.click()
        check_end(1)
        assert parse_qs(urlparse(page.url).query).get("signal") == ["rate"]
        page.reload()
        el("#acBodies").wait_for()
        expect(el("#acSignal")).to_have_value("rate")
        check_end(1)
        el("#acNext").click()
        expect(el("#acLeg")).to_have_value("2")
        expect(el("#acFixedState")).not_to_contain_text("/20 s")
        el("#acLegDetails summary").click()
        tr = el("#acLegStats tr").first
        tr.locator("td").nth(1).locator("button").click()
        check_end(0)
        expect(el("#acFixedState")).to_be_in_viewport()
        expect(el("#acTime")).to_be_in_viewport()
        tr.locator("td").last.locator("button").click()
        expect(el("#acPpoState")).to_contain_text("精稳保持")
        assert el("#acMoment").input_value() != "360"
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_THRESHOLD_URL"),
    reason="needs a matched case with a high initial angle and no CMG takeover",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_handover_eligibility_follows_measured_angle_after_hold(width):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=900))
        page.set_default_timeout(20000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        el = page.locator
        page.goto(os.environ["SAT_SIM_CMG_THRESHOLD_URL"])
        el("#acBodies").wait_for()
        expect(el("#acMoment")).to_have_value("0")
        expect(el("#acSample")).to_have_value("252004")
        expect(el("#acMode")).to_contain_text("保持期剩 10 s")
        expect(el("#acCriterion")).to_contain_text("两侧线圈均未通电")
        expect(el("#acSwitch button")).to_contain_text("最大角差 24.98°")
        expect(el("#acAfter")).to_be_hidden()
        el("#acSwitch button").click()
        expect(el("#acSignal")).to_have_value("measured")
        expect(el("#acMode")).to_contain_text("24.98°")
        expect(el("#acMoment")).to_have_value("20")
        expect(el("#acSignalHint")).to_contain_text("≥ 25°")
        expect(el("#acSeries [data-cmg-gate]")).to_have_count(2)
        expect(el("#acAngle [data-cmg-gate]")).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        el("#acAgainst").select_option("projected")
        expect(el("#acHandovers")).to_be_hidden()
        expect(el("#acSeries [data-cmg-gate]")).to_have_count(0)
        expect(el("#acSignalHint")).to_be_hidden()
        el("#acAgainst").select_option("paired")
        expect(el("#acSwitch button")).to_be_visible()
        expect(el("#acSeries [data-cmg-gate]")).to_have_count(2)
        el("#acSignal").select_option("drive")
        expect(el("#acSeries [data-cmg-gate]")).to_have_count(0)
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_CRUISE_URL"),
    reason="needs a large compound slew re-evaluated with CMG cruise steering",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_cruise_axes_follow_raw_archive_and_keep_protection(width, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=900))
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        el = page.locator
        page.goto(os.environ["SAT_SIM_CMG_CRUISE_URL"])
        expect(el("#acScenario")).to_contain_text("CMG 快速转向")
        expect(el("#history option:checked")).to_contain_text("CMG 快速转向")
        expect(el("#acSignal")).to_have_value("cmgCruise")
        expect(el("#acRepeatDrive")).to_have_value("cruise")
        assert el('#acActuators option[value="cruise"]').count() == 0
        idx = int(el("#acMoment").input_value())
        seed = el("#acSample").input_value()
        with page.expect_download(timeout=90000) as export:
            el("#download").click()
        path = tmp_path / export.value.suggested_filename
        export.value.save_as(path)
        with zipfile.ZipFile(path) as z:
            summary = json.loads(z.read("summary.json"))
            assert summary["cmg"]["cruise"]["mode"] in {"cruise-v1", "cruise-v2"}
            title = el("#history option:checked").inner_text()
            assert title.startswith(
                f"{len(summary['mission']['targets_deg'])} 个目标 · "
            )
            assert ("初版" in title) == (
                summary["cmg"]["cruise"]["mode"] == "cruise-v1"
            )
            assert not summary["settings"].get("cruise_steering")
            frames = json.loads(z.read(f"{seed}/cmg_learned.json"))["frames"]
            frame = frames[idx]
            wheel_frames = json.loads(z.read(f"{seed}/learned.json"))["frames"]
            wheel = wheel_frames[idx]
            assert frame["seconds"] == wheel["seconds"]
            assert "cmg_cruise_rad_s" not in wheel and "cmg_extra_nm" not in wheel
        assert frame["cmg_active"] and 0 < frame["cmg_extra_nm"] <= 0.04
        for key, value in [
            ("cmgCruise", np.linalg.norm(frame["cmg_cruise_rad_s"])),
            ("cmgExtra", frame["cmg_extra_nm"]),
        ]:
            assert value > 0.0001
            el("#acSignal").select_option(key)
            assert el("#acMoment").input_value() == str(idx)
            expect(el("#acSeriesText span").first).to_have_text("—")
            assert number(el("#acSeriesText span").last.inner_text()) == pytest.approx(
                value, abs=5.1e-5
            )
        expect(el("#acSignalHint")).to_contain_text("电机限矩")
        if not el("#acRaw").is_visible():
            el("#acTelemetry summary").click()
        expect(el("#acRaw")).to_contain_text("快速转向附加指令")
        expect(el("#acRaw")).to_contain_text("附加陀螺力矩预算")
        limit = summary["cmg"]["max_motor_nm"]
        hits = [
            i
            for i, f in enumerate(frames[:-1])
            if max(map(abs, f["cmg_ug_nm"])) >= limit - 1e-10
        ]
        if not el("#acDriveStats").is_visible():
            el("#acDriveDetails summary").click()
        cells = el("#acDriveStats tr", has_text="框架电机触限").locator("td")
        expect(cells.nth(-2)).to_have_text("—")
        assert number(cells.last.inner_text()) == pytest.approx(len(hits) * dyn.DT)
        if hits:
            cells.last.locator("button").click()
            expect(el("#acMoment")).to_have_value(str(hits[0]))
            expect(el("#acSignal")).to_have_value("cmgMotor")
            assert number(el("#acSeriesText span").last.inner_text()) == pytest.approx(
                limit
            )
        # A faster maneuver can cost more energy. Validate each leg against
        # both raw branches, including the first interval of the next target.
        el("#acLegDetails summary").click()
        expect(el("#acLegView button").last).to_contain_text("Wh")
        el("#acLegView button").last.click()
        legs = el("#acLegStats tr")
        mission = summary["mission"]
        assert legs.count() == len(mission["timeline"])

        def energy(f):
            return f["energy_wh"] + f["coil_wh"] + f.get("cmg_wh", 0)

        for i, stage in enumerate(mission["timeline"]):
            start = round(stage["start"] * mission["period_s"] / dyn.DT)
            end = round(stage["end"] * mission["period_s"] / dyn.DT)
            cells = legs.nth(i).locator("td")
            for col, raw in enumerate([wheel_frames, frames], start=1):
                amount = energy(raw[end]) - energy(raw[start])
                cell = cells.nth(col)
                link = cell.locator("button").first
                assert number(link.inner_text()) == pytest.approx(amount, abs=5.1e-5)
                if i == 1 and col == 2:
                    link.click()
                    expect(el("#acMoment")).to_have_value(str(end))
                    expect(el("#acSignal")).to_have_value("legEnergy")
                    assert number(
                        el("#acSeriesText span").last.inner_text()
                    ) == pytest.approx(amount, abs=5.1e-5)
                    el("#acNext").click()
                    first = energy(raw[end + 1]) - energy(raw[end])
                    assert number(
                        el("#acSeriesText span").last.inner_text()
                    ) == pytest.approx(first, abs=5.1e-5)
                if col == 1:
                    continue
                active = [j for j in range(start, end) if raw[j]["cmg_active"]]
                duty = cell.locator("small")
                if not active:
                    expect(duty).to_have_text("飞轮主用")
                else:
                    assert f"{len(active) * dyn.DT:.1f} s" in duty.inner_text()
                    if i == 3:
                        duty.locator("button").click()
                        expect(el("#acMoment")).to_have_value(str(active[0]))
                        expect(el("#acSignal")).to_have_value("cmgMode")
                        expect(el("#acSeriesText span").first).to_have_text("—")
        assert el("#acLegDetails").evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        el("#acLegView button").first.click()
        expect(el("#acLegTimingHint")).to_be_visible()
        if not el("#acRepeatDrive").is_visible():
            el("#acRepeatSequence summary").click()
        expect(el("#acBrakeHint")).to_contain_text("CMG 接管")
        el("#acGovernor").select_option("off")
        expect(el("#acRepeatDrive")).to_have_value("pair")
        expect(el("#acBrakeHint")).to_be_hidden()
        el("#acRepeatDrive").select_option("cruise")
        expect(el("#acGovernor")).to_have_value("on")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        legacy = os.getenv("SAT_SIM_CMG_BRAKE_URL")
        if legacy:
            page.goto(legacy)
            expect(el("#acSignal")).to_have_value("scale")
            expect(el("#acLegEnergySignal")).to_be_disabled()
            expect(el("#acLegView")).to_be_hidden()
            expect(el("#acCruiseSignal")).to_be_disabled()
            expect(el("#acExtraSignal")).to_be_disabled()
            expect(el("#acRaw")).not_to_contain_text("快速转向附加指令")
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_BRAKE_URL"),
    reason="needs a wheel-only stopping-distance reassessment paired with CMG",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_wheel_brake_trial_shows_which_side_used_it(width, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=920))
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        el = page.locator
        page.goto(os.environ["SAT_SIM_CMG_BRAKE_URL"])
        expect(el("#acBodies strong").first).to_have_text("飞轮提前制动")
        expect(el("#acBodies strong").last).to_have_text("CMG + 飞轮")
        expect(el("#history option:checked")).to_contain_text("飞轮提前制动")
        expect(el("#acSignal")).to_have_value("scale")
        idx = int(el("#acMoment").input_value())
        seed = el("#acSample").input_value()
        with page.expect_download(timeout=90000) as export:
            el("#download").click()
        path = tmp_path / export.value.suggested_filename
        export.value.save_as(path)
        with zipfile.ZipFile(path) as z:
            doc = json.loads(z.read("summary.json"))
            assert "wheel_brake" in doc["mission"]
            assert "wheel_brake" not in doc["policy"]["mission"]
            for col, branch in enumerate(["learned", "cmg_learned"]):
                frame = json.loads(z.read(f"{seed}/{branch}.json"))["frames"][idx]
                if not col:
                    assert 0 < frame["rate_scale"] < 1
                assert number(
                    el("#acSeriesText span").nth(col).inner_text()
                ) == pytest.approx(frame["rate_scale"], abs=5.1e-5)
        if not el("#acGovernor").is_visible():
            el("#acRepeatSequence summary").click()
        expect(el("#acGovernor")).to_have_value("brake")
        expect(el("#acBrakeHint")).to_contain_text("CMG 组合沿用原控制")
        el("#acRepeatDrive").select_option("reserve")
        expect(el("#acGovernor")).to_have_value("brake")
        el("#acGovernor").select_option("off")
        expect(el("#acBrakeHint")).to_be_hidden()
        expect(el("#acRepeatDrive")).to_have_value("pair")
        el("#acRepeatDrive").select_option("adaptive")
        expect(el("#acGovernor")).to_have_value("on")
        # Editing the next trial must not relabel the open recording.
        expect(el("#acBodies strong").first).to_have_text("飞轮提前制动")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_ENERGY_URL"),
    reason="needs mixed signs in the paired energy deltas",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_batch_energy_exception_opens_terminal_frame(width, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=920))
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        el = page.locator
        page.goto(os.environ["SAT_SIM_CMG_ENERGY_URL"])
        jump = el("#acEnergyCase")
        jump.wait_for()
        expect(el("#acScope")).to_have_value("batch")
        with page.expect_download(timeout=90000) as event:
            el("#download").click()
        path = tmp_path / event.value.suggested_filename
        event.value.save_as(path)
        arms = ["learned", "cmg_learned"]
        with zipfile.ZipFile(path) as z:
            cases = json.loads(z.read("summary.json"))["cases"]
            savings = {}
            for c in cases:
                a, b = (c[k] for k in arms)
                assert a["elapsed_s"] == b["elapsed_s"] and not (
                    a["stopped"] or b["stopped"]
                )
                savings[c["seed"]] = a["total_wh"] - b["total_wh"]
            cheaper = sum(savings.values()) >= 0
            opposite = {
                k: abs(v)
                for k, v in savings.items()
                if (v <= -0.00001 if cheaper else v >= 0.00001)
            }
            assert 0 < len(opposite) < len(cases)
            seed = max(opposite, key=opposite.get)
            expect(jump).to_have_text(
                f"{len(opposite)}/{len(cases)} 组" + ("多耗电" if cheaper else "更省电")
            )
            assert str(seed) in jump.get_attribute("title")
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            jump.click()
            expect(el("#acBodies")).to_be_visible()
            expect(el("#acScope")).to_have_value("case")
            expect(el("#acSample")).to_have_value(str(seed))
            expect(el("#acSignal")).to_have_value("allEnergy")
            expect(jump).to_have_count(0)
            for col, branch in enumerate(arms):
                frames = json.loads(z.read(f"{seed}/{branch}.json"))["frames"]
                expect(el("#acMoment")).to_have_value(str(len(frames) - 1))
                last = frames[-1]
                energy = last["energy_wh"] + last["coil_wh"] + last.get("cmg_wh", 0)
                assert number(
                    el("#acSeriesText span").nth(col).inner_text()
                ) == pytest.approx(energy, abs=5.1e-5)
            el("#acScope").select_option("batch")
            expect(jump).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_LIMIT_URL"),
    reason="needs a preloaded CMG batch with a near-limit sample",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_batch_speed_warning_finds_actual_peak_sample_and_frame(width, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=920))
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        el = page.locator
        page.goto(os.environ["SAT_SIM_CMG_LIMIT_URL"])
        el("#acWheelLimit").wait_for()
        expect(el("#acScope")).to_have_value("batch")
        expect(el("#acAgainst")).to_have_value("paired")
        with page.expect_download(timeout=90000) as event:
            el("#download").click()
        path = tmp_path / event.value.suggested_filename
        event.value.save_as(path)
        arms = ("learned", "cmg_learned")
        with zipfile.ZipFile(path) as z:
            summary = json.loads(z.read("summary.json"))
            rates = []
            for sample in summary["cases"]:
                for arm in arms:
                    frames = json.loads(z.read(f"{sample['seed']}/{arm}.json"))[
                        "frames"
                    ]
                    speed = (
                        np.abs([f["wheel_rad_s"] for f in frames]).max(axis=1)
                        * 30
                        / np.pi
                    )
                    rates.append(
                        (speed.max(), sample["seed"], arm, int(speed.argmax()))
                    )
        rpm, seed, arm, idx = max(rates, key=lambda r: r[0])
        limit = summary["mission"]["spacecraft"]["maxWheelSpeed"]
        assert 0 < limit - rpm <= summary["mission"]["guard_rpm"]
        assert el("#acSample").input_value() != str(seed)
        jump = el("#acWheelLimit")
        expect(jump).to_contain_text(f"样本 {seed}")
        expect(jump).to_contain_text(f"{limit - rpm:.3f} r/min")
        assert jump.evaluate("b=>b.scrollWidth<=b.clientWidth+1")
        jump.click()
        expect(el("#acMoment")).to_have_value(str(idx))
        expect(el("#acSignal")).to_have_value("rpm")
        expect(el("#acScope")).to_have_value("case")
        expect(el("#acSample")).to_have_value(str(seed))
        value = el("#acSeriesText span").nth(arms.index(arm))
        expect(value).to_have_text(f"{rpm:.4f}")
        wheel = el("#acBodies .acHardware").nth(arms.index(arm)).locator(".acRpmValue")
        assert max(abs(float(t)) for t in wheel.all_inner_texts()) == round(rpm, 2)
        assert wheel.evaluate_all("els=>els.every(e=>e.scrollWidth<=e.clientWidth+1)")
        page.reload()
        expect(el("#acBodies")).to_be_visible()
        expect(el("#acMoment")).to_have_value(str(idx))
        expect(el("#acSample")).to_have_value(str(seed))
        expect(el("#acSignal")).to_have_value("rpm")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_WORK_URL"),
    reason="needs an interval-metered maneuver with a paired wheel/CMG replay",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_interval_power_and_cumulative_energy_match_the_download(width, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=900))
        page.set_default_timeout(30000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        el = page.locator
        page.goto(os.environ["SAT_SIM_CMG_WORK_URL"])
        el("#acBodies").wait_for()
        expect(el("#acWheelLimit")).to_have_count(0)
        seed = el("#acSample").input_value()
        expect(el("#acSignal")).to_have_value("allPower")
        expect(el("#acMoment")).to_have_value("0")
        expect(el("#acSignalHint")).to_contain_text("0.5 s 的平均功率")
        expect(el("#acSeriesText span")).to_have_text(["—", "—"])
        with page.expect_download() as event:
            el("#download").click()
        path = tmp_path / event.value.suggested_filename
        event.value.save_as(path)
        with zipfile.ZipFile(path) as z:
            data = json.loads(z.read("summary.json"))
            sides = [
                json.loads(z.read(f"{seed}/{branch}.json"))["frames"]
                for branch in ("learned", "cmg_learned")
            ]
        assert data["mission"]["motor_work"] == "interval-positive-v1"
        assert el("#acSeries polyline").first.evaluate(
            "p=>p.points[0].y===p.points[1].y && p.points[0].x<p.points[1].x"
        )
        el("#acAfter").click()
        idx = int(el("#acMoment").input_value())
        assert sides[1][idx]["cmg_switch"] == "slew"
        el("#acNext").click()
        end = idx + 1
        expect(el("#acMoment")).to_have_value(str(end))

        def cumulative(f):
            return f["energy_wh"] + f["coil_wh"] + f.get("cmg_wh", 0)

        for side, text in zip(
            sides, el("#acSeriesText span").all_inner_texts(), strict=True
        ):
            dt = side[end]["seconds"] - side[idx]["seconds"]
            watts = (cumulative(side[end]) - cumulative(side[idx])) * (3600 / dt)
            assert number(text) == pytest.approx(watts, abs=0.000051)
        el("#acSignal").select_option("allEnergy")
        expect(el("#acMoment")).to_have_value(str(end))
        for side, text in zip(
            sides, el("#acSeriesText span").all_inner_texts(), strict=True
        ):
            assert number(text) == pytest.approx(cumulative(side[end]), abs=0.000051)
        page.reload()
        el("#acBodies").wait_for()
        expect(el("#acSignal")).to_have_value("allEnergy")
        expect(el("#acMoment")).to_have_value(str(end))
        el("#acDriveDetails summary").click()
        expect(el("#acIntegration")).to_contain_text("电机正功")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_METHOD_URLS"),
    reason="needs paired RK4 and DOP853 evaluations of the same learned policy",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_frozen_policy_slew_separates_training_and_replay_integrators(width):
    from playwright.sync_api import expect, sync_playwright

    urls = os.environ["SAT_SIM_CMG_METHOD_URLS"].split()
    expected = [("RK4", "4.83°", 106), ("DOP853（训练时为 RK4）", "4.82°", 107)]
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=900))
        page.set_default_timeout(20000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        el = page.locator
        for url, (method, angle, settled) in zip(urls, expected, strict=True):
            page.goto(url)
            el("#acBodies").wait_for()
            expect(el("#acMoment")).to_have_value("171")
            expect(el("#acSample")).to_have_value("252004")
            expect(el("#acAgainst")).to_have_value("paired")
            expect(el("#acMode")).to_contain_text(angle)
            el("#acDriveDetails summary").click()
            expect(el("#acIntegration")).to_have_text(
                f"动力学积分 {method} · 原始帧 0.5 s · 策略周期 4 s"
            )
            el("#acLegDetails summary").click()
            link = el("#acLegStats tr").first.locator("td").last.locator("button")
            expect(link).to_contain_text(f"{settled}.0 s")
            link.click()
            expect(el("#acMoment")).to_have_value(str(settled * 2))
            expect(el("#acPpoState")).to_contain_text("精稳保持")
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_POWER_URLS"),
    reason="needs a powered coil interval and a same-platform allocation comparison",
)
@pytest.mark.parametrize("width", [1440, 320])
def test_coil_activity_and_sub_milliwatt_hour_allocation_deltas(width):
    from playwright.sync_api import expect, sync_playwright

    powered, joint = os.environ["SAT_SIM_CMG_POWER_URLS"].split()
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=900))
        page.set_default_timeout(20000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        el = page.locator
        page.goto(powered)
        el("#acBodies").wait_for()
        expect(el("#acCriterion")).not_to_contain_text("两侧线圈均未通电")
        el("#acDriveDetails summary").click()
        tr = el("#acDriveStats tr", has_text="磁卸载通电")
        expect(tr.locator("td").last).to_have_text("未通电")
        expect(tr.locator("button")).to_have_text("34.0")
        tr.locator("button").click()
        expect(el("#acSignal")).to_have_value("coil")
        expect(el("#acMoment")).to_have_value("94")
        assert float(el("#acSeriesText span").first.inner_text()) > 0
        el("#acPrev").click()
        assert float(el("#acSeriesText span").first.inner_text()) == 0

        page.goto(joint)
        el("#acBodies").wait_for()
        summary = el("#acOutcome")
        expect(summary).to_contain_text("联合 PPO 相对常规分配")
        expect(summary).to_contain_text("少用 0.62 mWh")
        el("#acAgainst").select_option("eco")
        expect(summary).to_contain_text("联合 PPO 相对节能规则")
        expect(summary).to_contain_text("多用 0.62 mWh")
        el("#acAgainst").select_option("rule")
        expect(summary).to_contain_text("少用 1.24 mWh")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_OUTCOME_URLS"),
    reason="needs large, small and prematurely stopped wheel/CMG archives",
)
@pytest.mark.parametrize("width", [1440, 320])
def test_matched_slew_benefit_uses_common_stages_and_equal_horizons(width):
    from playwright.sync_api import expect, sync_playwright

    large, small, stopped = os.environ["SAT_SIM_CMG_OUTCOME_URLS"].split()
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=900))
        page.set_default_timeout(20000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        el = page.locator

        def show(url):
            page.goto(url)
            el("#acBodies").wait_for()
            expect(el("#acAgainst")).to_have_value("paired")
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")

        summary = el("#acOutcome")
        show(large)
        expect(summary).to_contain_text("2 段")
        expect(summary).to_contain_text("提前 64.25 s")
        expect(summary).to_contain_text("少用 0.264 Wh")
        el("#acScope").select_option("case")
        expect(summary).not_to_contain_text("提前")
        expect(summary).to_contain_text("少用 0.283 Wh")
        el("#acAgainst").select_option("projected")
        el("#acBodies").wait_for()
        expect(summary).not_to_contain_text("CMG")
        show(small)
        expect(summary).to_contain_text("CMG 未接管")
        expect(summary).to_contain_text("多用 0.080 Wh")
        show(stopped)
        expect(summary).to_contain_text("电量耗尽")
        expect(summary).to_contain_text("不比较整程耗电")
        expect(summary).not_to_contain_text("少用")
        el("#acLegDetails summary").click()
        el("#acLegView button").last.click()
        partial = el("#acLegStats tr", has_text="中途停止").locator("td").nth(1)
        partial.locator("button").click()
        expect(el("#acSignal")).to_have_value("legEnergy")
        expect(el("#acMoment")).to_have_value(str(round(4848 / dyn.DT)))
        shown = el("#acSeriesText span").first
        assert number(shown.inner_text()) == pytest.approx(
            number(partial.locator("button").inner_text()), abs=0.000051
        )
        el("#acNext").click()
        expect(shown).to_have_text("—")
        page.reload()
        el("#acBodies").wait_for()
        expect(el("#acLegView button").last).to_have_attribute("aria-pressed", "true")
        future = el("#acLegStats tr").last.locator("td").nth(1)
        expect(future).to_be_visible()
        expect(future).to_have_text("未执行")
        assert future.locator("button").count() == 0
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_CMG_ASSIST_URL"),
    reason="needs a high-momentum sample with automatic CMG assistance",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_early_wheel_support_is_visible_on_the_exact_frame(width):
    from playwright.sync_api import sync_playwright, expect

    url = os.environ["SAT_SIM_CMG_ASSIST_URL"]
    seed = int(parse_qs(urlparse(url).query)["sample"][0])
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=900))
        page.on("pageerror", lambda e: errors.append(str(e)))
        el = page.locator
        with page.expect_response(
            lambda r: r.url.endswith(f"/{seed}/cmg_eco")
        ) as event:
            page.goto(url)
        frames = event.value.json()["frames"]
        el("#acBodies").wait_for()
        peak = max(range(len(frames)), key=lambda i: frames[i]["cmg_share_relief"])
        f = frames[peak]
        assert (
            f["cmg_active"] and f["cmg_share_relief"] > 0 and f["cmg_wheel_share"] == 0
        )
        assert el("#acAgainst").input_value() == "rule"
        el("#acDriveDetails summary").click()
        tr = el("#acDriveStats tr", has_text="低余量增速补偿峰值")
        assert tr.locator("button").count() == 1
        tr.locator("button").click()
        expect(el("#acSignal")).to_have_value("cmgAssist")
        expect(el("#acMoment")).to_have_value(str(peak))
        el("#acTelemetry summary").click()
        t = el("#acRaw tr", has_text="请求 → 采用").locator("td").last
        assert t.inner_text() == f"0.00 → {100 * f['cmg_applied_share']:.2f}"
        for i in (peak, peak - 1):
            if i < peak:
                el("#acPrev").click()
            got = [number(x) for x in el("#acSeriesText span").all_inner_texts()]
            assert got == pytest.approx(
                [0, 100 * frames[i]["cmg_share_relief"]], abs=0.000051
            )
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.reload()
        el("#acBodies").wait_for()
        expect(el("#acMoment")).to_have_value(str(peak - 1))
        expect(el("#acSignal")).to_have_value("cmgAssist")
        el("#acAgainst").select_option("projected")
        expect(el("#acSignal")).to_have_value("momentum")
        assert el("#acAssistSignal").is_disabled()
        assert not errors
        browser.close()


@pytest.mark.skipif(
    not os.environ.get("SAT_SIM_CMG_RESERVE_URL"),
    reason="needs a CMG steering-reserve archive",
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_steering_reserve_signals_are_aligned_to_physical_frames(width):
    from playwright.sync_api import sync_playwright, expect

    url = os.environ["SAT_SIM_CMG_RESERVE_URL"]
    seed = int(parse_qs(urlparse(url).query)["sample"][0])
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = browser.new_page(viewport=dict(width=width, height=880))
        page.set_default_timeout(20000)
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        el = page.locator
        with page.expect_response(
            lambda r: r.url.endswith(f"/{seed}/cmg_joint")
        ) as event:
            page.goto(url)
        frames = event.value.json()["frames"]
        el("#acBodies").wait_for()
        assert "余量" in el("#acScenario").inner_text()
        assert "复评" in el("#acScenario").inner_text()
        assert str(seed) not in el("#summary").inner_text()
        assert el("#acAgainst").input_value() == "allocation"
        assert el("#acRepeatDrive").input_value() == "reserve"
        assert el("#acActuators").input_value() == "adaptive"
        el("#acRepeatSequence summary").click()
        el("#acGovernor").select_option("off")
        assert el("#acRepeatDrive").input_value() == "pair"
        el("#acRepeatDrive").select_option("reserve")
        assert el("#acGovernor").input_value() == "on"
        el("#acTelemetry summary").click()
        assert "冗余速率指令" in el("#acRaw").inner_text()
        el("#acScope").select_option("case")
        el("#acDriveDetails summary").click()
        el("#acDriveStats tr", has_text="主用期最小奇异值").locator(
            "button"
        ).last.click()
        i = int(el("#acMoment").input_value())
        assert i == min(
            (i for i, f in enumerate(frames) if f["cmg_active"]),
            key=lambda n: frames[n]["cmg_steering_margin"],
        )
        assert "最小奇异值" in el("#acSignalHint").inner_text()
        weak = [
            n
            for n, x in enumerate(frames[:-1])
            if x["cmg_active"] and x["cmg_steering_margin"] < 1
        ]
        duration = el("#acDriveStats tr", has_text="主用期余量").locator("td").last
        assert number(duration.inner_text()) == pytest.approx(len(weak) * dyn.DT)
        if weak:
            duration.locator("button").click()
            assert int(el("#acMoment").input_value()) == weak[0]
        else:
            assert duration.locator("button").count() == 0

        def focus(j):
            el("#acMoment").evaluate(
                """(s, n) => {
                s.value = n;
                s.dispatchEvent(new Event('input', {bubbles:true}));
            }""",
                j,
            )
            expect(el("#acTime")).to_have_text(f"{frames[j]['seconds']:.1f} s")

        for key, get_value in (
            ("cmgNull", lambda f: np.linalg.norm(f["cmg_null_rad_s"])),
            ("cmgCut", lambda f: f["cmg_scale_cut"]),
        ):
            el("#acSignal").select_option(key)
            j = max(range(len(frames)), key=lambda k: get_value(frames[k]))
            assert get_value(frames[j]) > 0
            focus(j)
            assert number(el("#acSeriesText span").last.inner_text()) == pytest.approx(
                get_value(frames[j]), abs=5.1e-5
            )
        if "cmg_guard_rad_s" in frames[0]:
            assert "低余量修正指令" in el("#acRaw").inner_text()
            el("#acSignal").select_option("cmgDeflect")
            j = max(
                range(len(frames)),
                key=lambda n: np.linalg.norm(frames[n]["cmg_guard_rad_s"]),
            )
            focus(j)
            correction = np.linalg.norm(frames[j]["cmg_guard_rad_s"])
            assert correction > 0
            assert number(el("#acSeriesText span").last.inner_text()) == pytest.approx(
                correction, abs=5.1e-5
            )
        else:
            assert el("#acDeflectSignal").is_disabled()
            assert "旧版" in el("#acScenario").inner_text()
        if "cmg_share_relief" in frames[0]:
            assert el("#acAssistSignal").is_enabled()
            assert "请求 → 采用" in el("#acRaw").inner_text()
            n = max(range(len(frames)), key=lambda j: frames[j]["cmg_share_relief"])
            if frames[n]["cmg_share_relief"] > 0:
                cell = (
                    el("#acDriveStats tr", has_text="低余量增速补偿峰值")
                    .locator("td")
                    .last
                )
                cell.locator("button").click()
                assert int(el("#acMoment").input_value()) == n
                assert el("#acSignal").input_value() == "cmgAssist"
                assert number(
                    el("#acSeriesText span").last.inner_text()
                ) == pytest.approx(100 * frames[n]["cmg_share_relief"], abs=0.000051)
                for name in ("cmg_applied_share", "cmg_wheel_share"):
                    assert f"{100 * frames[n][name]:.2f}" in el("#acRaw").inner_text()
        else:
            assert el("#acAssistSignal").is_disabled()
        el("#acSignal").select_option("cmgOpposition")
        focus(0)
        assert el("#acSeriesText span").last.inner_text() == "—"
        focus(i)
        f = frames[i - 1 : i + 1]
        q = quat(np.array([x["sigma_bn"] for x in f]))
        h = np.array(
            [(np.array(x["wheel_rad_s"]) + x["omega_rad_s"]) * dyn.JW for x in f]
        )
        inertial = dyn.rotate(q, h, True)
        wheel = dyn.rotate(q[1], (inertial[0] - inertial[1]) / dyn.DT)
        cmg = np.array(f[1]["cmg_torque_nm"])
        overlap = (
            np.linalg.norm(wheel) + np.linalg.norm(cmg) - np.linalg.norm(wheel + cmg)
        ) / 2
        assert number(el("#acSeriesText span").last.inner_text()) == pytest.approx(
            overlap, abs=5.1e-5
        )
        el("#acSignal").select_option("cmgNull")
        page.reload()
        el("#acBodies").wait_for()
        assert el("#acSignal").input_value() == "cmgNull"
        assert el("#acMoment").input_value() == str(i)
        el("#acAgainst").select_option("projected")
        expect(el("#acScenario")).to_contain_text("飞轮")
        assert el("#acSignal").input_value() == "momentum"
        assert el("#acNullSignal").is_disabled()
        assert el("#acDeflectSignal").is_disabled()
        expect(el("#acSignalHint")).to_be_hidden()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()
