"""Opt-in browser acceptance against an isolated, writable V4 service."""

import math
import os
from pathlib import Path

import pytest


def check_frame(page, rows, view, key):
    seq = int(page.locator("#cursor").input_value())
    f = rows[seq]
    state = page.evaluate("""() => {
      const scene = window.renderedScene;
      const obj = name => scene.getObjectByName(name);
      const canvas = document.querySelector('#viewport canvas');
      return {
        time: document.querySelector('#time').textContent,
        distance: +document.querySelector('#distance').textContent,
        rate: +document.querySelector('#rate').textContent,
        view: canvas.dataset.view, seq: +canvas.dataset.seq,
        points:['chief','deputy'].map(k => obj(k).position.toArray()),
        link:[...obj('separation').geometry.attributes.position.array],
        counts:['chief','deputy'].map(k=>obj(k+'-trail').geometry.drawRange.count),
        charts:[...document.querySelectorAll('.chart')].map(el=>[
          +el.dataset.seq,+el.dataset.value,+el.querySelector('circle').getAttribute('cx'),
          el.querySelector('output').textContent])
      };
    }""")
    assert state["view"] == view and state["seq"] == f["seq"] == seq
    assert state["time"] == f"{f['time_ns'] // 1000000000} s"
    assert abs(state["distance"] * 1000 - f["relative"]["range_m"]) < 0.000501
    assert abs(state["rate"] - f["relative"]["range_rate_m_s"]) < 0.00000051
    assert state["counts"] == [seq + 1] * 2
    for j, (i, value, x, label) in enumerate(state["charts"]):
        assert i == seq and value == f["relative"][key][j]
        assert x == pytest.approx(5 + 390 * seq / (len(rows) - 1))
        number, unit = label.split()
        assert abs(float(number) * (1000 if unit == "km" else 1) - value) < (
            0.000501 if key == "r_rtn_m" else 0.00000051
        )
    for i, role in enumerate(["chief", "deputy"]):
        pos = f[role]["r_n_m"]
        if view == "pair":
            pos = [
                (x - y) * 0.5 for x, y in zip(pos, f[["deputy", "chief"][i]]["r_n_m"])
            ]
        if view == "chief":
            pos = f["relative"]["r_rtn_m"] if i else [0, 0, 0]
        rendered = [pos[0], pos[2], -pos[1]]
        assert state["points"][i] == pytest.approx(rendered, abs=1e-8)
        assert state["link"][3 * i : 3 * i + 3] == pytest.approx(
            rendered, rel=1e-7, abs=1e-6
        )
    assert math.dist(*state["points"]) == pytest.approx(
        f["relative"]["range_m"], abs=1e-7
    )
    return seq


def open_custom_case(q, case):
    """The workbench can reopen the latest archive, including a triangle."""
    q("#config[open], #console:not([hidden])").first.wait_for()
    if not q("#config").is_visible():
        q("#create").click()
    q("#scenario").select_option("custom")
    q("[data-case=" + case + "]").click()


@pytest.mark.parametrize("case,width", [("same", 1440), ("drift", 390)])
def test_browser_formation(case, width):
    url = os.getenv("SAT_SIM_V4_TEST_URL")
    if not url:
        pytest.skip(
            "Set SAT_SIM_V4_TEST_URL to a disposable service; creates a formation run"
        )
    playwright = pytest.importorskip("playwright.sync_api")
    with (
        playwright.sync_playwright() as p,
        p.chromium.launch(
            channel="chrome", args=["--no-proxy-server", "--enable-unsafe-swiftshader"]
        ) as browser,
    ):
        a = browser.new_page(viewport={"width": width, "height": 900})
        errors = []
        a.on("pageerror", lambda e: errors.append(str(e)))
        a.goto(url + "/assets/workbench-v4.html")
        q = a.locator
        open_custom_case(q, case)
        assert q("#deputy-altitude_km").input_value() == (
            "501" if case == "drift" else "500"
        )
        assert a.evaluate(
            "document.querySelector('#config').scrollWidth<=document.querySelector('#config').clientWidth"
        )
        with a.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/formations"),
            timeout=120000,
        ) as result:
            q("#submit").click()
        assert result.value.ok
        ident = result.value.json()["id"]
        a.wait_for_url("**workbench-v4.html#" + ident)
        q("#console:not([inert])").wait_for()
        print(case, ident, flush=True)
        # Inspect actual Three.js scene objects and GPU buffer inputs, without test hooks in the app.
        a.evaluate("""async()=>{
          const {Scene}=await import('/assets/vendor/globe/three.module.js');
          Scene.prototype.onBeforeRender=function(){window.renderedScene=this};
        }""")
        q("#reset").click()
        base = url + "/formations/" + ident + "/telemetry?limit=1000&offset="
        rows = []
        for i in range(0, 3001, 1000):
            rows.extend(a.request.get(base + str(i)).json()["frames"])
        assert len(rows) == 3001
        assert check_frame(a, rows, "pair", "r_rtn_m") == 0
        q("#details").click()
        assert q("#deputy-altitude_km").is_disabled()
        assert (
            int(q("#deputy-altitude_km").input_value())
            == result.value.json()["config"]["deputy"]["altitude_km"]
        )
        q("#config [data-help]").click()
        playwright.expect(q("#helpTopics")).to_contain_text("初始相位")
        a.keyboard.press("Escape")
        playwright.expect(q("#config")).to_be_visible()
        assert q("#deputy-altitude_km").is_disabled()
        q("#config [data-close]").click()
        q("#cursor").fill("1532")
        for view in ["earth", "chief", "pair"]:
            q("[data-view=" + view + "]").click()
            assert check_frame(a, rows, view, "r_rtn_m") == 1532
            trail = a.evaluate("""()=>['chief','deputy'].map(role=>Array.from(
              renderedScene.getObjectByName(role+'-trail').geometry.attributes.position.array))""")
            for i, role in enumerate(["chief", "deputy"]):
                expected = []
                for frame in rows:
                    x, y, z = (
                        frame[role]["r_n_m"]
                        if view != "chief"
                        else (frame["relative"]["r_rtn_m"] if i else [0, 0, 0])
                    )
                    expected.extend([x, z, -y])
                assert trail[i] == pytest.approx(expected, rel=1e-7, abs=1e-6)
            if view == "chief":
                guide = q("#guide").bounding_box()
                n_axis = a.get_by_text("N", exact=True)
                axis = n_axis.bounding_box()
                assert (
                    axis["x"] >= guide["x"] + guide["width"]
                    or axis["y"] >= guide["y"] + guide["height"]
                )
                q("#guide").click()
                playwright.expect(q("#helpTopics")).to_contain_text("主星 RTN")
                q("#helpPanel [data-close]").click()
                assert check_frame(a, rows, view, "r_rtn_m") == 1532
            if os.getenv("V4_SCREEN_DIR"):
                a.screenshot(
                    path=Path(os.environ["V4_SCREEN_DIR"]) / f"{case}-{view}.png",
                    full_page=True,
                )
        q("#plus").click()
        q("#viewport canvas").press("ArrowRight")
        assert check_frame(a, rows, "pair", "r_rtn_m") == 1532
        q("#reset").click()
        q("#play").click()
        playwright.expect(q("#cursor")).not_to_have_value("1532")
        q("#play").click()
        stopped = check_frame(a, rows, "pair", "r_rtn_m")
        a.wait_for_timeout(350)
        assert check_frame(a, rows, "pair", "r_rtn_m") == stopped
        q("#next").click()
        assert check_frame(a, rows, "pair", "r_rtn_m") == stopped + 1
        q("#prev").click()
        q("[data-key=v]").click()
        assert check_frame(a, rows, "pair", "v_rtn_m_s") == stopped
        svg = q(".chart svg").nth(1)
        box = svg.bounding_box()
        svg.click(position={"x": box["width"] / 2, "y": 25})
        assert abs(check_frame(a, rows, "pair", "v_rtn_m_s") - 1500) <= 6
        q("#cursor").fill("3000")
        assert check_frame(a, rows, "pair", "v_rtn_m_s") == 3000
        q("#history").click()
        q('[data-id="' + ident + '"]').click()
        playwright.expect(q("#cursor")).to_have_value("0")
        assert check_frame(a, rows, "pair", "v_rtn_m_s") == 0
        for w in (320, 390, 1024, 1440):
            a.set_viewport_size({"width": w, "height": 840})
            assert a.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors, errors


@pytest.mark.parametrize(
    "modes",
    [
        [("off", 1440), ("ideal", 1440), ("fixed", 390)],
        [("fixed", 1440), ("pulse", 390)],
        [("pulse", 1440), ("events", 390)],
        [("events", 1440), ("wheels", 390)],
    ],
    ids=["hold", "pulse", "events", "wheels"],
)
def test_hold_comparison(modes):
    baseline = None
    for mode, width in modes:
        url = os.getenv("SAT_SIM_V4_TEST_URL")
        if not url:
            pytest.skip(
                "Set SAT_SIM_V4_TEST_URL to a disposable service; creates a formation run"
            )
        playwright = pytest.importorskip("playwright.sync_api")
        with (
            playwright.sync_playwright() as p,
            p.chromium.launch(
                channel="chrome",
                args=["--no-proxy-server", "--enable-unsafe-swiftshader"],
            ) as browser,
        ):
            a = browser.new_page(viewport={"width": width, "height": 900})
            errors = []
            a.on("pageerror", lambda e: errors.append(str(e)))
            a.goto(url + "/assets/workbench-v4.html")
            q = a.locator
            open_custom_case(q, "drift")
            q("#hold").select_option("off" if mode == "off" else "on")
            if mode != "off":
                q("#layout").select_option(
                    "fixed" if mode in ("pulse", "events", "wheels") else mode
                )
                if mode in ("pulse", "events", "wheels"):
                    q("#pulse").select_option("on")
                    if mode == "wheels":
                        q("#actuation").select_option("wheels")
                        q(".wheelGroup > summary").click()
                        q("#wheel_speed").fill("400")
                    q(".timingGroup > summary").click()
                    q("#integration").select_option(
                        "events" if mode in ("events", "wheels") else "mean"
                    )
                    for key, ms in zip(
                        ["open_s", "close_s", "min_pulse_s", "rise_s", "fall_s"],
                        [40, 30, 100, 80, 60],
                    ):
                        q("#" + key).fill(str(ms))
            assert q("#deputy-altitude_km").input_value() == ("501")
            assert a.evaluate(
                "document.querySelector('#config').scrollWidth<=document.querySelector('#config').clientWidth"
            )
            with a.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/formations"),
                timeout=120000,
            ) as result:
                q("#submit").click()
            assert result.value.ok
            ident = result.value.json()["id"]
            a.wait_for_url("**workbench-v4.html#" + ident)
            q("#console:not([inert])").wait_for()
            print(mode, ident, flush=True)
            base = url + "/formations/" + ident + "/telemetry?limit=1000&offset="
            rows = []
            for i in range(0, 3001, 1000):
                rows.extend(a.request.get(base + str(i)).json()["frames"])
            assert len(rows) == 3001
            a.reload()
            q("#console:not([hidden]):not([inert])").wait_for()
            q("[data-key=c]").click()
            q("#cursor").fill("2999")
            q("#next").click()
            rel = rows[-1]["relative"]
            print(rel, flush=True)
            for key, keys in [
                ("c", ["error_m", "thrust_n", "fuel_used_kg"]),
                ("e", None),
            ]:
                q("[data-key=" + key + "]").click()
                assert [
                    float(x.get_attribute("data-value")) for x in q(".chart").all()
                ] == ([rel[k] for k in keys] if keys else rel["error_rtn_m"])
            if mode != "off":
                q("[data-key=j]").click()
                expected = (
                    rel["jets_n"]
                    if mode in ("fixed", "pulse", "events", "wheels")
                    else [rel["thrust_n"], rel["fuel_used_kg"]]
                )
                assert [
                    float(x.get_attribute("data-value")) for x in q(".chart").all()
                ] == [rel["pointing_deg"], *expected]
                assert a.evaluate("document.documentElement.scrollWidth<=innerWidth")
            assert not errors
            import numpy as np
            from scipy.spatial.transform import Rotation

            if mode in ("fixed", "pulse", "events", "wheels"):
                assert q("#pulses svg").count() == (
                    3 if mode in ("events", "wheels") else 2
                )
                for rec in rel["valves"]:
                    assert f"{rec['first_s']:.4f} s" in q("#pulses").inner_text()
            if mode == "wheels":
                q("[data-key=w]").click()
                q("#cursor").fill("3")
                for j in range(3):
                    q("#wheel").select_option(index=j)
                    w = rows[3]["deputy"]["wheels"]
                    assert [
                        float(x.get_attribute("data-value")) for x in q(".chart").all()
                    ] == [w["speed_rad_s"][j], -w["motor_nm"][j], w["momentum_nms"][j]]
                assert a.evaluate("document.documentElement.scrollWidth<=innerWidth")
            impulses = [0.0, 0.0]
            fuel = 0.0
            for i, f in enumerate(rows):
                x = f["relative"]
                assert f["seq"] == i and f["time_ns"] == 2 * i * 10**9
                assert x["error_m"] == pytest.approx(
                    math.dist(x["r_rtn_m"], rows[0]["relative"]["r_rtn_m"])
                )
                thrust = math.hypot(*f["deputy"]["force_n"])
                assert thrust == pytest.approx(x["thrust_n"]) and thrust <= 1.00000001
                r = np.asarray(f["chief"]["r_n_m"])
                h = np.cross(r, f["chief"]["v_n_m_s"])
                radial, normal = r / np.linalg.norm(r), h / np.linalg.norm(h)
                basis = np.stack([radial, np.cross(normal, radial), normal])
                error = basis @ (f["deputy"]["r_n_m"] - r) - x["target_rtn_m"]
                assert np.max(np.abs(error - x["error_rtn_m"])) < 1e-8
                axis = Rotation.from_mrp(f["deputy"]["sigma_bn"]).apply([1.0, 0.0, 0.0])
                if mode != "off" and x["direction_n"]:
                    angle = np.degrees(
                        np.arccos(np.clip(axis @ x["direction_n"], -1, 1))
                    )
                    assert abs(angle - x["pointing_deg"]) < 1e-6
                if mode in ("fixed", "pulse", "events", "wheels"):
                    assert (
                        np.linalg.norm(axis * thrust - f["deputy"]["force_n"]) < 1e-10
                    )
                    for j, rec in enumerate(x["valves"]):
                        profile = rec["profile"]
                        if mode in ("pulse", "events", "wheels"):
                            assert not rec["width_s"] or rec["width_s"] >= 0.1
                        impulse = sum(
                            (b - a) * (u + v) / 2
                            for (a, u), (b, v) in zip(profile, profile[1:])
                        )
                        impulses[j] += impulse
                        assert abs(impulses[j] - rec["total_ns"]) < 1e-8
                        assert abs(impulse - 2 * x["jets_n"][j]) < 1e-8
                    left, right = x["jets_n"]
                    assert 0 <= min(left, right) <= max(left, right) <= 0.500000001
                    assert left + right == pytest.approx(thrust)
                    assert (right - left) * 0.25 == pytest.approx(x["jet_torque_nm"][2])
                    assert math.hypot(*x["actuator_nm"]) <= 0.060000001
                fuel += 2 * thrust / (220 * 9.80665)
                assert x["fuel_used_kg"] == pytest.approx(fuel)
                assert f["deputy"]["mass_kg"] == pytest.approx(80 - fuel)
                if i and mode in ("events", "wheels"):
                    samples = x["events"]
                    assert samples[0][0] == f["time_ns"] - 2000000000
                    assert samples[-1] == [
                        f["time_ns"],
                        *f["deputy"]["sigma_bn"],
                        *f["deputy"]["omega_bn_b_rad_s"],
                    ]
                    assert all(a[0] < b[0] for a, b in zip(samples, samples[1:]))
                    t0, *_, w0 = samples[0]
                    peak = max(
                        abs(s[-1] - w0 - (samples[-1][-1] - w0) * (s[0] - t0) / 2e9)
                        for s in samples
                    )
                    assert peak == pytest.approx(x["peak_ripple_rad_s"])
                if mode == "wheels":
                    w = f["deputy"]["wheels"]
                    assert np.allclose(
                        w["momentum_nms"],
                        np.array(w["speed_rad_s"]) * 0.002,
                        atol=1e-12,
                    )
                    assert np.allclose(x["actuator_nm"], -np.array(w["motor_nm"]))
                    if i:
                        ev = np.array(x["events"])
                        absolute = np.array(w["event_speed_rad_s"]) + ev[:, 4:7]
                        change = 0.002 * (absolute - absolute[0])
                        impulse = np.outer((ev[:, 0] - ev[0, 0]) * 1e-9, w["motor_nm"])
                        assert np.max(abs(change - impulse)) < 1e-8
                if baseline:
                    assert f["chief"] == baseline[i]["chief"]
            if baseline is None:
                baseline = rows
            if mode == "off":
                assert fuel == 0 and rel["error_m"] > 9000
                baseline = rows
            else:
                initial = rows[0]["deputy"].copy()
                if mode == "wheels":
                    assert initial.pop("wheels")["speed_rad_s"] == [0.0] * 3
                assert initial == baseline[0]["deputy"]
                assert 0 < fuel < 2 and rel["error_m"] < 1


def test_two_orbit_unload():
    url = os.getenv("SAT_SIM_V4_TEST_URL")
    if not url:
        pytest.skip("Requires disposable V4 browser service")
    playwright = pytest.importorskip("playwright.sync_api")
    with (
        playwright.sync_playwright() as engine,
        engine.chromium.launch(
            channel="chrome", args=["--no-proxy-server", "--enable-unsafe-swiftshader"]
        ) as browser,
    ):
        for case, width in [("off", 1440), ("on", 390)]:
            a = browser.new_page(viewport={"width": width, "height": 900})
            errors = []
            a.on("pageerror", lambda e: errors.append(str(e)))
            a.goto(url + "/assets/workbench-v4.html")
            q = a.locator
            open_custom_case(q, "drift")
            q("#hold").select_option("on")
            q("#layout").select_option("fixed")
            q("#actuation").select_option("wheels")
            q(".wheelGroup > summary").click()
            q("#pulse").select_option("on")
            q(".timingGroup > summary").click()
            q("#integration").select_option("events")
            q("#duration").fill("12000")
            q("#viscous").fill("0.000001")
            q("#unload").select_option(case)
            if case == "on":
                q("#dipole_am2").fill("10")
                q("#start_fraction").fill("0.2")
                q("#stop_fraction").fill("0.1")
            assert q("#deputy-altitude_km").input_value() == ("501")
            assert a.evaluate(
                "document.querySelector('#config').scrollWidth<=document.querySelector('#config').clientWidth"
            )
            with a.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/formations"),
                timeout=300000,
            ) as result:
                q("#submit").click()
            assert result.value.ok, result.value.text()
            ident = result.value.json()["id"]
            a.wait_for_url("**workbench-v4.html#" + ident)
            q("#console:not([inert])").wait_for()
            print(case, ident, flush=True)

            a.reload()
            q("#console:not([hidden]):not([inert])").wait_for(timeout=100000)
            q("[data-key=w]").click()
            for t in [3, 7, 3000, 6000]:
                q("#cursor").fill(str(t))
                f = a.request.get(
                    url + "/formations/" + ident + "/telemetry?limit=1&offset=" + str(t)
                ).json()["frames"][0]
                w = f["deputy"]["wheels"]
                q("#wheelView").select_option("power")
                for j in range(3):
                    q("#wheel").select_option(index=j)
                    assert [
                        float(el.get_attribute("data-value"))
                        for el in q(".chart").all()
                    ] == [w[k][j] for k in ["friction_nm", "power_w", "energy_wh"]]
                q("#wheelView").select_option("mag")
                status = q("#wheelStatus").inner_text()
                assert status == (
                    "未启用"
                    if case == "off"
                    else "卸载中"
                    if w["unloading"]
                    else "待机"
                )
                assert float(
                    q(".chart").last.get_attribute("data-value")
                ) == pytest.approx(math.hypot(*w["magnetic_nm"]) * 1e6)
            assert not errors, errors
            for t in [3, 1848, 2001, 6000]:
                q("#cursor").fill(str(t))
                w = a.request.get(
                    url + "/formations/" + ident + "/telemetry?limit=1&offset=" + str(t)
                ).json()["frames"][0]["deputy"]["wheels"]
                q("#wheelView").select_option("battery")
                assert [
                    float(el.get_attribute("data-value")) for el in q(".chart").all()
                ] == [w["load_w"], w["coil_w"], w["soc"] * 100]
                q("#wheelView").select_option("thermal")
                for j in range(3):
                    q("#wheel").select_option(index=j)
                    assert [
                        float(el.get_attribute("data-value"))
                        for el in q(".chart").all()
                    ] == [w["wheel_c"][j], w["heat_w"][j], w["plate_c"]]
                print("thermal", t, w["soc"], w["wheel_c"], flush=True)
            assert not errors, errors
            a.close()


def test_long_hold_archive():
    """Read-only check of a standard 48 h or 7 d J2 reconfiguration."""
    import json
    import sqlite3
    from pathlib import Path

    url = os.getenv("SAT_SIM_V4_TEST_URL")
    run = os.getenv("SAT_SIM_V4_LONG_ID")
    path = os.getenv("SAT_SIM_V4_LONG_DB")
    if not (url and run and path):
        pytest.skip(
            "Set SAT_SIM_V4_TEST_URL, SAT_SIM_V4_LONG_ID and SAT_SIM_V4_LONG_DB"
        )
    pytest.importorskip("playwright.sync_api")
    from playwright.sync_api import expect, sync_playwright
    from contextlib import closing

    with closing(
        sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        with (
            sync_playwright() as p,
            p.chromium.launch(
                channel="chrome",
                args=["--no-proxy-server", "--enable-unsafe-swiftshader"],
            ) as b,
        ):
            a = b.new_page(viewport=dict(width=1440, height=900))
            errors = []
            a.on("pageerror", lambda e: errors.append(str(e)))

            a.goto(url + "/assets/workbench-v4.html#" + run)
            a.set_default_timeout(90000)
            a.locator("#segment:visible").wait_for()
            a.locator("#create:enabled").wait_for()
            a.locator("[data-key=t]").click()

            def check(n):
                expect(a.locator("#seq")).to_have_text(
                    "原始帧 #" + str(n), timeout=90000
                )
                expect(a.locator("#viewport canvas")).to_have_attribute(
                    "data-seq", str(n), timeout=3000
                )
                raw = json.loads(
                    db.execute(
                        "select payload from telemetry where run=? and stream='relative' and seq=?",
                        (run, n),
                    ).fetchone()[0]
                )
                vals = a.locator("#charts section").evaluate_all(
                    "xs=>xs.map(x=>Number(x.dataset.value))"
                )
                assert vals == [
                    raw[k] for k in ["error_m", "speed_error_m_s", "thrust_n"]
                ], (n, vals, raw["error_m"])
                assert all(
                    x == str(n)
                    for x in a.locator("#charts section").evaluate_all(
                        "xs=>xs.map(x=>x.dataset.seq)"
                    )
                )

            a.locator("#segment").select_option(index=1)
            check(11123)
            a.locator("#cursor").fill("11481")
            check(22604)
            a.locator("#next").click()
            check(22605)
            a.locator("#prev").click()
            check(22604)
            opts = a.locator("#burnJump option")
            for i in range(6, opts.count()):
                val = opts.nth(i).get_attribute("value")
                a.locator("#burnJump").select_option(index=i)
                check(int(val))
            a.set_viewport_size(dict(width=320, height=760))
            count = a.locator("#segment option").count()
            start = int(a.locator("#segment option").last.get_attribute("value"))
            a.locator("#segment").select_option(index=count - 1)
            check(start)
            final = int(a.locator("#cursor").get_attribute("max"))
            a.locator("#cursor").fill(str(final))
            check(start + final)
            assert count in (16, 53)
            assert start + final in (172800, 604800)
            assert (
                not errors and a.evaluate("document.documentElement.scrollWidth") == 320
            )


def test_triangle_replay():
    """Compare archived native frames to actual rendered objects and chart values."""
    import json
    import sqlite3
    from contextlib import closing
    import numpy as np

    url = os.getenv("SAT_SIM_V4_TEST_URL")
    db_path = os.getenv("SAT_SIM_V4_LONG_DB")
    rid = os.getenv("SAT_SIM_V4_TRIANGLE_ID")
    if not url or not db_path or not rid:
        pytest.skip(
            "Set SAT_SIM_V4_TEST_URL, SAT_SIM_V4_LONG_DB, SAT_SIM_V4_TRIANGLE_ID"
        )
    playwright = pytest.importorskip("playwright.sync_api")
    with (
        closing(
            sqlite3.connect(
                Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=120
            )
        ) as db,
        playwright.sync_playwright() as p,
        p.chromium.launch(
            channel="chrome", args=["--no-proxy-server", "--enable-unsafe-swiftshader"]
        ) as browser,
    ):
        a = browser.new_page(viewport=dict(width=1440, height=960))
        errors = []
        a.on("pageerror", lambda err: errors.append(str(err)))
        responses = []
        a.on(
            "response",
            lambda response: (
                responses.append(response)
                if f"/formations/{rid}/telemetry?" in response.url
                else None
            ),
        )
        a.set_default_timeout(120000)
        q = a.locator
        a.goto(url + "/assets/workbench-v4.html#" + rid)
        q("#triStatus:visible").wait_for()
        streams = {
            name: iter(
                db.execute(
                    "SELECT seq,time_ns,payload FROM telemetry WHERE run=? AND stream=? ORDER BY seq",
                    (rid, name),
                )
            )
            for name in ("chief", "deputy", "third", "relative")
        }
        seen = 0
        for response in responses:
            for frame_data in response.json()["frames"]:
                for name, stream in streams.items():
                    seq, ns, payload = next(stream)
                    assert seq == seen == frame_data["seq"]
                    assert ns == frame_data["time_ns"]
                    assert frame_data[name] == json.loads(payload)
                seen += 1
        assert seen == int(q("#cursor").get_attribute("max")) + 1
        assert all(next(stream, None) is None for stream in streams.values())
        q("#create:enabled").wait_for()
        a.evaluate("""async()=>{
          const {Scene}=await import('/assets/vendor/globe/three.module.js');
          Scene.prototype.onBeforeRender=function(){window.renderedScene=this};
        }""")
        names = ["chief", "deputy", "third"]

        def frame(i):
            return {
                name: json.loads(payload)
                for name, payload in db.execute(
                    "select stream,payload from telemetry where run=? and seq=?",
                    (rid, i),
                )
            }

        def chart(expected):
            actual = q("#charts section").evaluate_all(
                "xs=>xs.map(x=>+x.dataset.value)"
            )
            np.testing.assert_allclose(actual, expected, rtol=1e-12, atol=1e-11)

        for view in ["pair", "earth", "chief"]:
            q("#views [data-view=" + view + "]").click()
            for i in [
                0,
                99,
                300,
                round(int(q("#cursor").get_attribute("max")) / 2),
                int(q("#cursor").get_attribute("max")),
            ]:
                q("#cursor").fill(str(i))
                f = frame(i)
                points = np.array([f[k]["r_n_m"] for k in names])
                if view == "pair":
                    # Three.Vector3.divideScalar multiplies by the reciprocal.
                    points -= points.sum(axis=0) * (1.0 / len(points))
                if view == "chief":
                    points = np.array(
                        [[0, 0, 0]]
                        + [
                            f["relative"]["edges"]["chief-" + k]["r_rtn_m"]
                            for k in names[1:]
                        ]
                    )
                xyz = points[:, [0, 2, 1]] * [1, 1, -1]
                state = a.evaluate(
                    """(names)=>{
                 const obj=k=>window.renderedScene.getObjectByName(k);
                 return {points:names.map(k=>obj(k).position.toArray()),
                   counts:names.map(k=>obj(k+'-trail').geometry.drawRange.count),
                   ends:names.map(k=>{const tr=obj(k+'-trail');return [...tr.geometry.attributes.position.array.slice((tr.geometry.drawRange.count-1)*3,tr.geometry.drawRange.count*3)]}),
                   link:[...obj('separation').geometry.attributes.position.array]};
                }""",
                    names,
                )
                np.testing.assert_allclose(state["points"], xyz, atol=1e-7, rtol=0)
                assert state["counts"] == [i + 1] * 3
                np.testing.assert_array_equal(
                    state["link"], xyz[[0, 1, 2, 0]].astype(np.float32).flatten()
                )
                np.testing.assert_array_equal(
                    state["ends"],
                    (
                        np.array([f[k]["r_n_m"] for k in names])[:, [0, 2, 1]]
                        * [1, 1, -1]
                        if view == "pair"
                        else xyz
                    ).astype(np.float32),
                )
        for key, e in f["relative"]["edges"].items():
            q("#baseline").select_option(key)
            assert float(q("#distance").inner_text()) == pytest.approx(
                e["range_m"] / 1000, abs=5.1e-7
            )
            for kind, field in zip("rve", ["r_rtn_m", "v_rtn_m_s", "error_rtn_m"]):
                q("[data-key=" + kind + "]").click()
                chart(e[field])
        q("[data-key=fleet]").click()
        for name in names:
            q("#member").select_option(name)
            chart([math.hypot(*f[name][k]) for k in ("r_n_m", "v_n_m_s", "force_n")])
        if "power" in f["chief"]:
            q("[data-key=triPower]").click()
            for name in names:
                q("#member").select_option(name)
                power = f[name]["power"]
                chart([power["solar_w"], power["load_w"], 100 * power["soc"]])
            if "wheel_c" in f["third"].get("wheels", {}):
                q("[data-key=triHeat]").click()
                for name in ("deputy", "third"):
                    q("#member").select_option(name)
                    rw = f[name]["wheels"]
                    for axis in range(3):
                        q("#triAxis").select_option(index=axis)
                        chart([rw["power_w"][axis], rw["coil_w"], rw["wheel_c"][axis]])
        q("#prev").click()
        assert q("#viewport canvas").get_attribute("data-seq") == str(i - 1)
        q("#next").click()
        assert q("#viewport canvas").get_attribute("data-seq") == str(i)
        for width in [375, 320]:
            a.set_viewport_size(dict(width=width, height=810))
            assert a.evaluate("document.documentElement.scrollWidth") == width
        assert not errors


def test_recapture_replay():
    """Use an already sealed E experiment. Never start another 90-day run here."""
    url = os.getenv("SAT_SIM_V4_TEST_URL")
    ident = os.getenv("SAT_SIM_V4_RECAPTURE_ID")
    if not url or not ident:
        pytest.skip("Set SAT_SIM_V4_TEST_URL and SAT_SIM_V4_RECAPTURE_ID")
    playwright = pytest.importorskip("playwright.sync_api")
    with (
        playwright.sync_playwright() as p,
        p.chromium.launch(
            channel="chrome", args=["--no-proxy-server", "--enable-unsafe-swiftshader"]
        ) as browser,
    ):
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.set_default_timeout(120000)
        q = page.locator
        endpoint = f"{url}/formations/{ident}"
        meta = page.request.get(endpoint).json()
        h = meta["recapture"]
        step = meta["config"]["step_s"]
        seq = h["first_confirmed_s"] // step
        base = f"{url}/assets/workbench-v4.html#{ident}"
        page.goto(base + "@" + str(h["first_loss_s"] // step))

        def verify(t, state):
            canvas = q("#viewport canvas")
            playwright.expect(canvas).to_have_attribute(
                "data-seq", str(t), timeout=120000
            )
            raw = page.request.get(f"{endpoint}/telemetry?offset={t}&limit=1").json()
            frame = raw["frames"][0]
            geometry = frame["relative"]["geometry"]
            assert frame["seq"] == t and geometry["capture_state"] == state
            assert q("#seq").inner_text().endswith("#" + str(t))
            assert (
                q("#fleetError")
                .inner_text()
                .startswith(f"{geometry['error_pct']:.3f}%")
            )
            assert q("#shapePass").inner_text() == f"{geometry['pass_pct']:.2f}%"
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        verify(h["first_loss_s"] // step, "lost")
        q("#captureTitle").click()
        q("#captureJump").select_option(str(h["first_return_s"] // step))
        verify(h["first_return_s"] // step, "confirming")
        q("#captureJump").select_option(str(seq))
        verify(seq, "locked")
        assert page.url == base + "@" + str(seq)
        page.set_viewport_size({"width": 320, "height": 810})
        page.reload()
        verify(seq, "locked")
        q("#prev").click()
        verify(seq - 1, "confirming")
        q("#next").click()
        verify(seq, "locked")

        # Guidance stays out of the telemetry and changes with the active form.
        q("#guide").focus()
        page.keyboard.press("Enter")
        playwright.expect(q("#helpTopics")).to_contain_text("确认捕获")
        page.keyboard.press("Escape")
        playwright.expect(q("#guide")).to_be_focused()
        q("#fleetOpen").click()
        q("#naturalBox > summary").click()
        q("#naturalKind").select_option("E")
        q("#geometryMode").select_option("recapture")
        q("#naturalSpan").select_option("focus")
        assert "连续合格" not in q("#fleetDialog").inner_text()
        q("#fleetDialog [data-help]").click()
        assert "5,680" in q("#helpTopics").inner_text()
        assert "38.32 g" in q("#helpTopics").inner_text()
        assert q("#helpPanel").evaluate("el=>el.scrollWidth<=el.clientWidth")
        page.keyboard.press("Escape")
        playwright.expect(q("#fleetDialog")).to_be_visible()
        assert q("#naturalSpan").input_value() == "focus"
        q("#geometryMode").select_option("safe")
        q("#fleetClose").click()
        # Read-only help uses the archive, even after editing a different policy.
        q("#details").click()
        assert "自主恢复" in q("#fleetControl option:checked").inner_text()
        q("#fleetDialog [data-help]").click()
        playwright.expect(q("#helpTopics")).to_contain_text("5,680")
        page.keyboard.press("Escape")
        q("#fleetClose").click()
        q("#create").click()
        q("#scenario").select_option("triangle")
        q("#config [data-help]").click()
        playwright.expect(q("#helpTopics")).to_contain_text("三角形")
        assert "5,680" not in q("#helpTopics").inner_text()
        q("#helpPanel [data-close]").click()
        playwright.expect(q("#config")).to_be_visible()
        q("#config [data-close]").click()
        verify(seq, "locked")
