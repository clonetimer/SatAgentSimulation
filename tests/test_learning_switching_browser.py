"""Exercise an 8025 RL-A multi-target evaluation with an initial large slew."""

import json
import os
from urllib.parse import parse_qs, urlparse
from zipfile import ZipFile

import pytest


@pytest.mark.skipif(
    not os.environ.get("SAT_SIM_RLA_URL"), reason="needs an RL-A archive"
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_selector_timeline_and_immutable_hardware(width, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    url = os.environ["SAT_SIM_RLA_URL"]
    ident = parse_qs(urlparse(url).query)["archive"][0]
    errors = []
    with sync_playwright() as p:
        b = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = b.new_page(viewport=dict(width=width, height=940))
        page.set_default_timeout(20000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        el = page.locator
        posts = []
        page.on(
            "request", lambda r: posts.append(r.url) if r.method == "POST" else None
        )
        page.goto(url.split("?")[0] + "?example=rl-a")
        expect(el("#train")).to_be_enabled()
        expect(el("#acTrainingLaw")).to_have_value("rla")
        expect(el("#acActuators")).to_have_value("reserve")
        expect(el("#acPreview")).to_contain_text("3 个目标")
        expect(el("#hint")).to_contain_text("每 0.5 秒")
        expect(el("#hint")).to_contain_text("每 4 秒")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        el("#acActuators").select_option("wheels")
        expect(el("#acTrainingLaw")).to_be_disabled()
        el("#acActuators").select_option("reserve")
        expect(el("#acTrainingLaw")).to_be_enabled()
        assert not posts
        page.goto(url)
        el("#acBodies").wait_for()
        expect(el("#train")).to_be_enabled()
        assert el("#acAgainst").is_hidden()
        assert el("#acTrainingLaw").input_value() == "rla"
        assert el("#acBodies strong").all_inner_texts() == ["固定门限", "RL-A"]
        assert el("#acGovernor").is_disabled() and el("#acRepeatDrive").is_disabled()
        with page.expect_download() as save:
            el("#download").click()
        path = tmp_path / save.value.suggested_filename
        save.value.save_as(path)
        assert path.name == "v5-momentum-" + ident + ".zip"
        with ZipFile(path) as z:
            d = json.loads(z.read("summary.json"))
            seed = int(el("#acSample").input_value())
            records = [
                json.loads(z.read(f"{seed}/{branch}.json"))
                for branch in ("cmg_projected", "cmg_rla")
            ]
        assert d["policy_source"] and d["settings"]["autonomous_switching"]
        events = sorted(
            {i for r in records for i, f in enumerate(r["frames"]) if f["cmg_switch"]}
        )
        assert events[0] == 20 and len(events) > 2

        def verify(i):
            expect(el("#acTime")).to_have_text(f"{i / 2:.1f} s")
            assert el("#acMoment").input_value() == str(i)
            selected = el("#acSignal").input_value()
            key = {"cmgMode": "cmg_active", "cmgRequest": "cmg_requested"}[selected]
            frames = [r["frames"][i] for r in records]
            assert el("#acSeriesText span").all_inner_texts() == [
                "CMG" if f[key] else "飞轮" for f in frames
            ]
            for v, f in zip(
                el("#acAngleText span").all_inner_texts(), frames, strict=True
            ):
                assert float(v) == pytest.approx(f["error_deg"], abs=0.000051)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        el("#acSignal").select_option("cmgMode")
        el("#acMoment").press("Home")
        el("#acNext").click()
        verify(1)
        expect(el("#acMode")).to_contain_text("还需保持")
        el("#acSignal").select_option("cmgRequest")
        verify(1)
        el("#acSignal").select_option("cmgMode")
        for j in events:
            el("#acAfter").click()
            verify(j)
            assert str(j / 2).removesuffix(".0") + " s" in el("#acSwitch").inner_text()
        assert el("#acAfter").is_disabled()
        el("#acBefore").click()
        verify(events[-2])
        el("#acLegHeading").click()
        points = el("#acLegStats .acSwitchTimes button")
        assert points.count() == sum(
            f["cmg_switch"] is not None for r in records for f in r["frames"]
        )
        points.first.click()
        verify(events[0])
        el("details:has(>table #acRaw) > summary").click()
        table = el("#acRaw")
        expect(table).to_contain_text("请求主用")
        expect(table).to_contain_text("保持期剩余")
        probability = records[1]["actions"][
            records[1]["frames"][events[0]]["decision"]
        ]["cmg_probability"]
        expect(table).to_contain_text(f"{100 * probability:.2f}")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.reload()
        el("#acBodies").wait_for()
        verify(events[0])
        assert not errors
        b.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_RLA_DYNAMIC_URL"), reason="needs a four-arm RL-A holdout"
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_dynamic_replay_switch_and_reward_attribution(width, tmp_path):
    from playwright.sync_api import expect, sync_playwright

    url = os.environ["SAT_SIM_RLA_DYNAMIC_URL"]
    with sync_playwright() as p:
        b = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = b.new_page(viewport=dict(width=width, height=940))
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        el = page.locator
        page.goto(url.split("?")[0] + "?example=rl-a-benefit")
        expect(el("#train")).to_be_enabled()
        expect(el("#acTrainingLaw")).to_have_value("rlad")
        expect(el("#acCostName")).to_have_text("基础扣分")
        el("#acTrainingLaw").select_option("rlac")
        expect(el("#acCostName")).to_have_text("每次切换扣分")
        el("#acTrainingLaw").select_option("rlad")
        el("#acCost").fill("0")
        assert not el("#setup").evaluate("f=>f.checkValidity()")
        page.goto(url)
        el("#acBodies").wait_for()
        expect(el("#acAgainst")).to_have_value("dynamicFixed")
        expect(el("#acTrainingLaw")).to_have_value("rlad")
        assert el("#acRepeatDrive").is_disabled() and el("#acGovernor").is_disabled()
        with page.expect_download() as save:
            el("#download").click()
        dest = tmp_path / "four.zip"
        save.value.save_as(dest)
        order = ["cmg_cadence", "cmg_rla", "cmg_cost", "cmg_dynamic"]
        with ZipFile(dest) as z:
            d = json.loads(z.read("summary.json"))
            seed = int(el("#acSample").input_value())
            raw = {b: json.loads(z.read(f"{seed}/{b}.json")) for b in order}
        assert d["settings"]["dynamic_cost"]
        assert {r["strategy"] for r in raw.values()} == set(order)
        assert d["policy_source"]
        el("#acScope").select_option("case")
        el("#acSignal").select_option("cmgMode")
        el("details:has(>table #acRaw) > summary").click()
        el("details:has(>table #acRewards) > summary").click()

        def cells(table, name):
            return (
                el("#" + table + " tr")
                .filter(has_text=name)
                .locator("td")
                .all_inner_texts()[1:]
            )

        el("#acMoment").fill("19")
        assert cells("acRaw", "本帧交接") == ["—", "—"]
        el("#acNext").click()
        case = next(c for c in d["cases"] if c["seed"] == seed)
        for i, branch in enumerate(order):
            for label, col in (
                ("必要交接", "necessary_count"),
                ("部分收益", "partial_count"),
                ("疑似无效往返", "low_return_count"),
                ("切换次数", "switch_count"),
            ):
                assert int(cells("acStats", label)[i]) == case[branch][col]
        for comparison, left, display in (
            ("dynamicRule", "cmg_cadence", "同频门限"),
            ("dynamicOriginal", "cmg_rla", "原 RL-A"),
            ("dynamicFixed", "cmg_cost", "固定代价"),
        ):
            el("#acAgainst").select_option(comparison)
            expect(el("#acBodies strong")).to_have_text([display, "动态代价"])
            expect(el("table.acFour")).to_have_attribute("data-left", left)
            expect(el("#acMoment")).to_have_value("20")
            expect(el("#acSwitch")).to_contain_text("必要交接")
            before, caption, after = [
                el("#ac" + part).bounding_box()
                for part in ("Before", "Switch", "After")
            ]
            assert abs(before["y"] - after["y"]) <= 1
            assert before["x"] + before["width"] <= caption["x"]
            assert caption["x"] + caption["width"] <= after["x"] + 1
            assert cells("acRaw", "本帧交接") == ["必要交接"] * 2
            assert cells("acRaw", "接管需求") == ["100.00"] * 2
            assert cells("acRaw", "机动进展") == ["—"] * 2
            expect(el(".acSwitchTimes button").first).to_have_attribute(
                "title", "定位到CMG接管的原始帧 · 必要交接 · 免扣"
            )
            assert all(float(s) == 0 for s in cells("acRewards", "实际切换"))
            assert all(float(s) == 0 for s in cells("acRaw", "切换扣分"))
            visible = el("table.acFour th:visible").all_inner_texts()
            assert visible == (
                ["指标", "同频门限", "原 RL-A", "固定代价", "动态代价"]
                if width == 1440
                else ["指标", display, "动态代价"]
            )
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert el("table.acFour").evaluate(
                "e=>Array.from(e.querySelectorAll('th,td')).every(c=>c.scrollWidth<=c.clientWidth+1)"
            )
            for side, arm in enumerate((left, "cmg_dynamic")):
                assert float(cells("acRewards", "至步末累计")[side]) == pytest.approx(
                    raw[arm]["actions"][2]["cumulative"], abs=0.00051
                )
        el("#acAfter").click()
        frame = int(el("#acMoment").input_value())
        assert frame > 20
        for j, arm in enumerate(("cmg_cost", "cmg_dynamic")):
            f = raw[arm]["frames"][frame]
            hand = (
                raw[arm]["actions"][f["decision"]].get("handover")
                if f["cmg_switch"]
                else None
            )
            assert cells("acRaw", "同目标前次交接")[j] == ("10.0" if hand else "—")
            if hand:
                assert float(cells("acRaw", "机动进展")[j]) == pytest.approx(
                    100 * hand["progress"], abs=0.0051
                )
        if cost := os.getenv("SAT_SIM_RLA_COST_URL"):
            old = parse_qs(urlparse(cost).query)["archive"][0]
            el("#history").select_option(old)
            expect(el("#acTrainingLaw")).to_have_value("rlac")
            expect(el("table.acFour")).to_have_count(0)
            expect(el("#acStats")).not_to_contain_text("疑似无效往返")
            el("#history").select_option(d["id"])
            expect(el("#acStats")).to_contain_text("疑似无效往返")
        assert not errors
        b.close()


@pytest.mark.skipif(
    not os.getenv("SAT_SIM_RLA_COST_URL"), reason="needs a three-arm RL-A archive"
)
@pytest.mark.parametrize("width", [1440, 390, 320])
def test_cost_comparison_granted_events_and_scores(width, tmp_path):
    """Check all pair selectors at the same instant, including a held request."""
    from playwright.sync_api import expect, sync_playwright

    url = os.environ["SAT_SIM_RLA_COST_URL"]
    with sync_playwright() as p:
        b = p.chromium.launch(
            channel=os.getenv("SAT_SIM_BROWSER_CHANNEL"),
            headless=True,
            args=["--no-proxy-server"],
        )
        page = b.new_page(viewport=dict(width=width, height=940))
        page.set_default_timeout(30000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        el = page.locator
        page.goto(url.split("?")[0] + "?example=rl-a-cost")
        expect(el("#train")).to_be_enabled()
        expect(el("#acTrainingLaw")).to_have_value("rlac")
        expect(el("#acCost")).to_be_visible()
        el("#acCost").fill("0")
        assert not el("#setup").evaluate("f=>f.checkValidity()")
        el("#acTrainingLaw").select_option("rla")
        expect(el("#acCost")).to_be_disabled()
        expect(el("#acCost")).to_be_hidden()
        assert el("#setup").evaluate("f=>f.checkValidity()")
        el("#acTrainingLaw").select_option("rlac")
        el("#acCost").fill("2.5")
        assert el("#setup").evaluate("f=>f.checkValidity()")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.goto(url)
        el("#acBodies").wait_for()
        assert el("#acTrainingLaw").input_value() == "rlac"
        assert el("#acRepeatDrive").is_disabled() and el("#acGovernor").is_disabled()
        assert el("#acAgainst option").count() == 3
        with page.expect_download() as save:
            el("#download").click()
        dest = tmp_path / "case.zip"
        save.value.save_as(dest)
        with ZipFile(dest) as z:
            d = json.loads(z.read("summary.json"))
            seed = int(el("#acSample").input_value())
            data = {
                k: json.loads(z.read(f"{seed}/{k}.json"))
                for k in ("cmg_cost", "cmg_cadence", "cmg_rla")
            }
        cost = d["mission"]["handover_cost"]["points"]
        assert float(el("#acCost").input_value()) == cost
        if el("#acScope").is_visible():
            el("#acScope").select_option("case")
        el("#acSignal").select_option("cmgMode")
        el("details:has(>table #acRewards) > summary").click()
        el("details:has(>table #acRaw) > summary").click()
        el("#acMoment").press("Home")
        el("#acNext").click()
        expect(el("#acMode")).to_contain_text("还需保持")

        def cells(table, name):
            return (
                el(f"#{table} tr")
                .filter(has_text=name)
                .locator("td")
                .all_inner_texts()[1:]
            )

        assert cells("acRewards", "实际切换") == ["0.000", "0.000"]
        el("#acAfter").click()
        for compare, left, right, names in (
            ("costLearned", "cmg_rla", "cmg_cost", ["原 RL-A", "新 RL-A"]),
            ("costRule", "cmg_cadence", "cmg_cost", ["同频门限", "新 RL-A"]),
            ("costReference", "cmg_cadence", "cmg_rla", ["同频门限", "原 RL-A"]),
        ):
            el("#acAgainst").select_option(compare)
            expect(el("#acBodies strong")).to_have_text(names)
            assert el("#acMoment").input_value() == "20"
            expect(el("#acRewardTime")).to_contain_text("两组均在 10 s 切换")
            assert cells("acRewards", "实际切换") == [f"{-cost:.3f}"] * 2
            assert cells("acRaw", "机构决策时刻") == ["8.0", "8.0"]
            assert cells("acRaw", "选择 CMG 概率").count("—") == int(
                left == "cmg_cadence"
            )
            assert el("#acStats").locator("xpath=../thead//th").all_inner_texts() == [
                "指标",
                "同频门限",
                "原 RL-A",
                "新 RL-A",
            ]
            for j, k in enumerate(("cmg_cadence", "cmg_rla", "cmg_cost")):
                run = next(c for c in d["cases"] if c["seed"] == seed)[k]
                assert int(cells("acStats", "切换次数")[j]) == run["switch_count"]
                assert float(cells("acStats", "切换扣分")[j]) == pytest.approx(
                    run["switch_penalty"], abs=0.0051
                )
                assert float(cells("acStats", "累计奖励")[j]) == pytest.approx(
                    run["score"], abs=0.0051
                )
            for j, k in enumerate((left, right)):
                assert float(cells("acRewards", "至步末累计")[j]) == pytest.approx(
                    data[k]["actions"][2]["cumulative"], abs=0.00051
                )
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.reload()
        el("#acBodies").wait_for()
        assert el("#acAgainst").input_value() == "costReference"
        assert el("#acMoment").input_value() == "20"
        if el("#acScope").is_visible():
            el("#acScope").select_option("batch")
        el("#acAgainst").select_option("costLearned")
        # Verify the event link independently from raw active-actuator flags.
        diff = None
        with ZipFile(dest) as z:
            for case in d["cases"]:
                runs = [
                    json.loads(z.read(f"{case['seed']}/{k}.json"))["frames"]
                    for k in ("cmg_rla", "cmg_cost")
                ]
                for idx, (a, b_frame) in enumerate(zip(*runs)):
                    if a["cmg_active"] != b_frame["cmg_active"]:
                        if diff is None or idx < diff[0]:
                            diff = (idx, case["seed"])
                        break
        if diff is not None:
            el("#acSwitchDiff").click()
            expect(el("#acSample")).to_have_value(str(diff[1]))
            expect(el("#acSignal")).to_have_value("cmgMode")
            expect(el("#acMoment")).to_have_value(str(diff[0]))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        else:
            expect(el("#acSwitchDiff")).to_have_count(0)
        # Changing archives in place must also restore the two-column layout
        # and remove the fee from both the setup form and the step ledger.
        if old_id := d["reference"]["id"]:
            el("#history").select_option(old_id)
            expect(el("#acBodies strong")).to_have_text(["固定门限", "RL-A"])
            expect(el("#acTrainingLaw")).to_have_value("rla")
            expect(el("#acCost")).to_be_disabled()
            expect(el("#acAgainst")).to_be_hidden()
            expect(el("#acStats").locator("xpath=../thead//th")).to_have_count(3)
            expect(el("#acStats")).not_to_contain_text("切换扣分")
            expect(el("#acRewards")).not_to_contain_text("实际切换")
            el("#history").select_option(d["id"])
            expect(el("#acBodies strong")).to_have_text(["原 RL-A", "新 RL-A"])
            expect(el("#acTrainingLaw")).to_have_value("rlac")
            expect(el("#acCost")).to_be_enabled()
            expect(el("#acStats").locator("xpath=../thead//th")).to_have_count(4)
            expect(el("#acStats")).to_contain_text("切换扣分")
            expect(el("#acRewards")).to_contain_text("实际切换")
        assert not errors
        b.close()
