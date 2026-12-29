"""Opt-in replay test. Uses an actual V5 URL and its exported native telemetry."""

import json
import math
import os
from urllib.parse import parse_qs, urlsplit

import pytest


def read_number(text):
    return float(text.replace("−", "-"))


@pytest.mark.parametrize("key", ["SAT_SIM_ATTITUDE_URL", "SAT_SIM_ROBUST_ATTITUDE_URL"])
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_pointing_page(width, key):
    if not os.getenv(key):
        pytest.skip(f"needs {key}")
    robust = key == "SAT_SIM_ROBUST_ATTITUDE_URL"
    playwright = pytest.importorskip("playwright.sync_api")
    address = os.environ[key]
    query = parse_qs(urlsplit(address).query)
    with (
        playwright.sync_playwright() as p,
        p.chromium.launch(
            channel=os.environ.get("SAT_SIM_BROWSER_CHANNEL"),
            args=["--no-proxy-server"],
        ) as browser,
    ):
        page = browser.new_page(
            viewport=dict(width=width, height=932), has_touch=width < 600
        )
        page.set_default_timeout(30000)
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.goto(address)
        loc = page.locator
        loc("#history:enabled").wait_for()
        assert loc("#history").input_value() == query["archive"][0]
        assert loc("#task").input_value() == (
            "robust_attitude" if robust else "attitude"
        )
        assert loc("#acAgainst").is_visible() == robust
        assert loc("#acProfile").is_visible() == robust
        assert loc("#missionReplay").is_hidden() and loc("#missionRules").is_hidden()
        assert loc("#acReplay").is_visible() and loc("#acReport").is_visible()
        with page.expect_download() as download:
            loc("#download").click()
        data = json.loads(download.value.path().read_text(encoding="utf8"))
        assert data["id"] == query["archive"][0]
        cases = [data, *data["holdouts"]]
        seed = query.get("sample", [str(data["seed"])])[0]
        case = next(c for c in cases if str(c["seed"]) == seed)
        assert loc("#acSample").input_value() == seed
        native = data["mission"]["sample_s"]
        first = int(float(query.get("t", [0])[0]) / native)
        assert loc("#acMoment").input_value() == str(first)
        compare = query.get("compare", ["baseline"])[0] if robust else "baseline"
        keys = (compare, "learned")

        def check_time(i):
            assert loc("#acTime").inner_text() == f"{i * native:.1f} s"
            assert loc("#acMoment").input_value() == str(i)
            values = loc("#acAngleText span").all_inner_texts()
            assert len(values) == 2
            for key, text in zip(keys, values, strict=True):
                assert read_number(text) == pytest.approx(
                    case[key]["frames"][i]["error_deg"], abs=0.00006
                )
            for name in ("acSeries", "acAngle"):
                assert loc("#" + name + " line").get_attribute("x1") == loc(
                    "#" + name + " circle"
                ).first.get_attribute("cx")

        def check_width():
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not page.evaluate("""() => Array.from(document.querySelectorAll(
                '#acReplay button,#acReport button,#acAngles input,#acNoiseFields input,#acScope,#acSignal,#repeat button'
            )).some(el=>el.offsetWidth&&el.scrollWidth>el.clientWidth+2)""")

        check_time(first)
        check_width()
        if robust:
            assert loc("#acWheel").input_value() == data["wheel_profile"]
            assert loc("#acAgainst").input_value() == compare
            for left in ("nominal", "compensated", "baseline", compare):
                loc("#acAgainst").select_option(left)
                keys = (left, "learned")
                check_time(first)
                for n, branch in enumerate(keys):
                    cells = loc("#acStats tr").first.locator("td")
                    assert (
                        cells.nth(n + 1).inner_text()
                        == f"{data['evaluation'][branch]['settled_count']} / {len(cases)}"
                    )
                check_width()
        if robust:
            # A branch can settle even when no run settles in both arms.
            for n, branch in enumerate(keys):
                value = loc("#acStats tr").nth(1).locator("td").nth(n + 1).inner_text()
                t = data["evaluation"][branch]["settled_s"]
                if t is None:
                    assert value == "—"
                else:
                    assert read_number(value) == pytest.approx(t, abs=0.051)
        loc("#acScope").select_option("case")
        if robust:
            for name in keys:
                trace = case[name]
                if trace["settled_s"] is not None:
                    continue
                frames = trace["frames"]
                outcome = loc("#acOutcome").inner_text()
                if frames[-1]["inside"]:
                    last_bad = max(i for i, f in enumerate(frames) if not f["inside"])
                    duration = frames[-1]["seconds"] - frames[last_bad + 1]["seconds"]
                    assert f"连续达标 {duration:.1f} / 20 s" in outcome
                else:
                    assert "超限" in outcome
            for n, branch in enumerate(keys):
                first_guard = next(
                    (
                        i
                        for i, f in enumerate(case[branch]["frames"])
                        if any(f["speed_limited"])
                    ),
                    None,
                )
                if first_guard is not None:
                    loc("#acStats tr", has_text="轮速保护").locator("td").nth(
                        n + 1
                    ).locator("button").click()
                    check_time(first_guard)
                    assert loc("#acSignal").input_value() == "guard"
        for n, key in enumerate(keys):
            time = case[key]["settled_s"]
            button = (
                loc("#acStats tr").nth(1).locator("td").nth(n + 1).locator("button")
            )
            if time is None:
                assert button.count() == 0
            else:
                button.click()
                check_time(int(time / native))
        rect = loc("#acAngle").bounding_box()
        loc("#acAngle").click(position={"x": 48 + (rect["width"] - 56) * 0.5, "y": 30})
        middle = (len(case["baseline"]["frames"]) - 1) // 2
        check_time(middle)
        loc("#acPrev").click()
        check_time(middle - 1)
        loc("#acNext").click()
        check_time(middle)
        signals = ["rate", "torque", "power", "energy", "soc", "rpm"]
        if robust:
            signals.extend(["guard", "clipped", "measured", "disturbance", "wanted"])
        for signal in signals:
            loc("#acSignal").select_option(signal)
            values = loc("#acSeriesText span").all_inner_texts()
            for name, val in zip(keys, values, strict=True):
                f = case[name]["frames"][middle]
                expected = dict(
                    rate=f["rate_dps"],
                    torque=math.hypot(*f["torque_nm"]),
                    power=sum(f["wheel_w"]),
                    energy=f["energy_wh"],
                    soc=100 * f["soc"],
                    rpm=max(map(abs, f["wheel_rad_s"])) * 30 / math.pi,
                )
                if robust:
                    expected.update(
                        guard=int(any(f["speed_limited"])),
                        clipped=int(any(abs(v) >= 0.2 - 1e-10 for v in f["motor_nm"])),
                        measured=f["measured_error_deg"],
                        disturbance=1000 * math.hypot(*f["disturbance_nm"]),
                        wanted=max(map(abs, f["request_nm"])),
                    )
                expected = expected[signal]
                assert read_number(val) == pytest.approx(
                    expected, abs=0.0051 if signal == "soc" else 0.00006
                )
        loc("#acSpeed").select_option("4")
        loc("#acPlay").click()
        page.wait_for_function(
            "n=>Number(document.querySelector('#acMoment').value)>=n", arg=middle + 2
        )
        loc("#acPlay").click()
        i = int(loc("#acMoment").input_value())
        assert middle + 1 < i < len(case["baseline"]["frames"]) - 1
        page.wait_for_timeout(280)
        check_time(i)
        loc("#acTelemetry summary").click()
        loc("#acReplay details").last.locator("summary").click()
        check_width()
        for n, key in enumerate(keys):
            current = case[key]["frames"][i]
            act = case[key]["actions"][current["decision"]]
            cumulative = loc("#acRewards tr").last.locator("td").nth(n + 1).inner_text()
            assert read_number(cumulative) == pytest.approx(
                act["cumulative"], abs=0.0051
            )
            for k, field in enumerate(
                ("omega_rad_s", "torque_nm", "wheel_rad_s", "wheel_w", "sigma_bn")
            ):
                xyz = (
                    loc("#acRaw tr")
                    .nth(k)
                    .locator("td")
                    .nth(n + 1)
                    .inner_text()
                    .split()
                )
                assert list(map(read_number, xyz)) == pytest.approx(
                    current[field], abs=0.00051
                )
        page.reload()
        loc("#history:enabled").wait_for()
        check_time(i)
        if robust:
            assert loc("#acScope").input_value() == "case"
            assert loc("#acSignal").input_value() == signals[-1]
        assert loc("#acSample").input_value() == seed
        loc("#acSample").select_option(str(cases[-1]["seed"]))
        assert loc("#acMoment").input_value() == "0"
        assert loc("#task").is_hidden()
        loc("#acExpand").click()
        assert loc("#task").is_visible()
        loc("#acTargetSetup summary").click()
        assert loc("#acRoll").is_visible()
        check_width()
        if robust:
            loc("#acUncertainty summary").click()
            for id, name in [
                ("acNoise", "attitude_sigma_deg"),
                ("acGyro", "gyro_sigma_dps"),
                ("acLoad", "disturbance_mnm"),
            ]:
                assert (
                    float(loc("#" + id).input_value())
                    == data["mission"]["uncertainty"][name]
                )
            check_width()
        loc("#task").select_option("distributed")
        assert loc("#acNoise").is_hidden() and loc("#acNoise").is_disabled()
        assert loc("#acRoll").is_disabled() and loc("#acRoll").is_hidden()
        assert loc("#p4Reference").is_visible()
        assert loc("#steps").input_value() in ("10", "30", "60")
        assert loc("#episodes option", has_text="120").evaluate(
            "o=>o.disabled && o.hidden && o.matches(':disabled')"
        )
        loc("#task").select_option("attitude")
        assert loc("#p4Reference").is_hidden() and loc("#acRoll").is_enabled()
        assert loc("#steps").input_value() == str(data["steps"])
        if robust:
            assert loc("#acNoise").is_hidden() and loc("#acNoise").is_disabled()
            loc("#task").select_option("robust_attitude")
            assert loc("#acNoise").is_visible() and loc("#acNoise").is_enabled()
        assert not errors
