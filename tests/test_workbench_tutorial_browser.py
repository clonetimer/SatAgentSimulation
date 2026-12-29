"""Use a real browser. The default test runs the portable tutorial with no service."""

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from scripts.lite_workbench.export_tutorial import render


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    exe = os.environ.get("SAT_SIM_BROWSER_EXECUTABLE")
    if not exe or not Path(exe).is_file():
        pytest.skip("Set SAT_SIM_BROWSER_EXECUTABLE to a Chromium executable")
    with playwright.sync_playwright() as pw:
        with pw.chromium.launch(executable_path=exe) as child:
            yield child


@pytest.fixture
def offline(browser, tmp_path):
    file = tmp_path / "卫星仿真交互教程.html"
    file.write_text(render(), encoding="utf-8")
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("request", lambda req: errors.append(req.url) if req.url.startswith("http") else None)
    page.set_default_timeout(4500)
    page.goto(file.as_uri())
    yield page
    page.close()
    assert not errors


@pytest.mark.parametrize("width", [1440, 390, 320])
def test_portable_lesson_workflow_and_layout(offline, width):
    p = offline
    p.set_viewport_size({"width": width, "height": 844})
    assert p.locator("a[data-lab]").count() == 0
    for version in range(2, 6):
        p.locator(f'.topics a[href="#v{version}"]').click()
        p.locator(f'.topics a[href="#v{version}"][aria-current]').wait_for()
        p.click("#paths")
        assert p.locator(".recipe").count() >= 4
        p.locator(".recipe summary").first.click()
        assert p.evaluate("document.querySelector('dialog').scrollWidth<=document.querySelector('dialog').clientWidth")
        p.keyboard.press("Escape")
        assert p.evaluate("document.body.scrollWidth<=innerWidth")
    for lesson in p.evaluate("SatLessons.lessons"):
        key = lesson["id"]
        p.evaluate("id=>location.hash='#lesson/'+id", key)
        p.locator("h1", has_text=lesson["title"]).wait_for()
        assert p.evaluate("document.body.scrollWidth<=innerWidth"), key
        if key in {"first", "residual", "drift", "energy"}:
            p.click("#extension>summary")
            before = p.inner_text(".trial output")
            p.select_option("#changeOne", index=1)
            result = p.inner_text(".trial output")
            assert result != before
            assert {"first": "13 帧", "residual": "0.01006", "drift": "992.82", "energy": "0.12770"}[key] in result
            assert p.evaluate("document.body.scrollWidth<=innerWidth")
            p.click("#extension>summary")
        assert p.evaluate("document.querySelectorAll('#plot path.grid').length>=2")
        if width < 500:
            assert p.locator("#task").bounding_box()["y"] < p.locator("#plot").bounding_box()["y"]
        if key == "first":
            p.click("#verify")
            assert "第 1 步" in p.inner_text("#feedback")
            p.click("#hint")
            assert p.inner_text("#helpText") == lesson["hint"]
            p.click("#answer")
            assert lesson["why"] in p.inner_text("#helpText")
            assert not p.inner_text("#badge")
            p.click("#pin")
            p.click("#following")
            assert "百分点" in p.inner_text("#delta-soc")
        if p.locator("select#seek").count():
            p.select_option("#seek", str(lesson["target"]))
        else:
            p.fill("#seek", str(lesson["target"]))
            p.press("#seek", "Enter")
        assert float(p.input_value("#seek")) == lesson["target"]
        if key == "first":
            p.check('input[name="answer"][value="0"]')
            p.click("#verify")
            assert "再检查" in p.inner_text("#feedback")
        p.check(f'input[name="answer"][value="{lesson["answer"]}"]')
        p.click("#verify")
        assert "核对通过" in p.inner_text("#feedback"), key
        assert p.evaluate("document.body.scrollWidth<=innerWidth"), key
        assert p.evaluate("""() => {
          const labels=[...document.querySelectorAll('#plot text')].filter(n=>n.getAttribute('y')<200);
          return labels.every(n=>n.getBBox().x>=-1) &&
            new Set(labels.map(n=>n.textContent)).size===labels.length;
        }"""), key
    p.reload()
    p.click("#records")
    assert "20 / 20 课通过" in p.inner_text(".recordSummary")


def test_search_tour_portability_and_safe_notes(offline, tmp_path):
    p = offline
    p.click("#tour")
    for _ in range(4):
        p.click("#forward")
    assert not p.locator("dialog").is_visible()
    p.keyboard.press("Control+k")
    p.fill("#search", "故障注入")
    p.locator(".recipe summary").first.click()
    assert "添加事件" in p.locator(".recipe[open]").inner_text()
    p.fill("#search", "从一次短训练")
    p.press("#search", "Enter")
    p.locator("h1", has_text="从一次短训练").wait_for()
    p.click("#instructions")
    assert "2042" in p.inner_text("#panel")
    assert "第 16～20 课共用一组实操" in p.inner_text("#panel")
    p.click("#close")
    p.get_by_text("记笔记", exact=True).click()
    note = "<img src=x onerror=alert(1)> 同一初态"
    p.fill("#note", note)
    p.click("#records")
    assert note in p.inner_text("#notes")
    assert p.locator("#notes img").count() == 0
    with p.expect_download() as info:
        p.click("#export")
    path = tmp_path / "progress.json"
    info.value.save_as(path)
    state = json.loads(path.read_bytes())
    assert state["drafts"]["decision"]["note"] == note
    p.evaluate("localStorage.clear()")
    p.reload()
    p.click("#records")
    p.set_input_files("#backup", {"name": "invalid.json", "mimeType": "application/json", "buffer": b"{}"})
    p.locator("#backupState", has_text="无法读取").wait_for()
    p.set_input_files("#backup", path)
    p.locator("#backupState", has_text="已合并").wait_for()
    assert note in p.inner_text("#notes")
    assert p.locator("#notes img").count() == 0
    p.keyboard.press("Escape")
    p.reload()
    assert p.input_value("#note") == note


# Explicit opt-in only. These seven routes submit real tasks to a disposable local
# service and exercise the guide against the actual controls, without API mocks.
LABS = {
    "offline": "first", "live": "step", "heater": "domains", "ring": "edge",
    "same": "pair", "drift": "drift", "attitude": "decision",
}


def _follow_guide(p, lab):
    def target(selector, text=None):
        return p.locator(f"{selector}[data-sat-target]", has_text=text)

    def tap(selector, text=None, timeout=10000):
        target(selector, text).click(timeout=timeout)

    if lab in {"offline", "live"}:
        tap("#objectCreate")
        if lab == "offline":
            tap("#checkObject", "检查配置")
            tap("#checkObject", "启动离线仿真")
            target("#scrub").press("End", timeout=30000)
            assert p.get_attribute("#scrub", "max") == "6"
        else:
            target("#objectMode").select_option("limited")
            target("#liveDesign input").fill("12")
            tap("#liveDesign button", "检查配置")
            tap("#liveDesign button", "创建会话")
            for label in ["启动", "暂停", "单步", "继续"]:
                tap("#liveMonitor button", label, timeout=20000)
    elif lab == "heater":
        tap("#create")
        target("[name=duration]").fill("10")
        target("[name=calibrate_heater]").select_option("on")
        tap("#params summary", "热控")
        for domain in ["physical", "simulation"]:
            target(f'[name="{domain}.temperature_c"]').fill("7")
        target('[name="physical.battery_heater_power_w"]').fill("65")
        tap("#save")
        tap("[data-act=start]")
        cursor = target("#cursor")
        cursor.press("Home", timeout=45000)
        for _ in range(4):
            cursor.press("ArrowRight")
        tap("[data-to=fit]")
        assert p.input_value("#cursor") == "4"
    elif lab in {"same", "drift", "ring"}:
        # An empty archive list automatically opens the dual-spacecraft editor.
        p.locator("#config[open], #create[data-sat-target], #fleetOpen[data-sat-target]").first.wait_for()
        if lab == "ring":
            if p.locator("#config[open]").count():
                tap("#config [data-close]")
            tap("#fleetOpen")
            tap("#naturalBox summary")
            target("#naturalKind").select_option("E")
            tap("#naturalRun")
        else:
            if not p.locator("#config[open]").count():
                tap("#create")
            if p.input_value("#scenario") != "custom":
                target("#scenario").select_option("custom")
            if p.get_attribute(f"[data-case={lab}]", "aria-pressed") != "true":
                tap(f"[data-case={lab}]")
            target("#duration").fill("600")
            tap("#submit")
        target("#cursor").press("End", timeout=60000)
        if lab != "ring":
            assert p.input_value("#cursor") == "300"
    else:
        assert lab == "attitude"
        p.locator("#acExpand[data-sat-target], #task:visible").first.wait_for()
        if not p.locator("#task").is_visible():
            tap("#acExpand")
        if p.input_value("#episodes") != "4":
            target("#episodes").select_option("4")
        if p.input_value("#seed") != "42":
            target("#seed").fill("42")
        tap("#train")
        tap("#acNext", timeout=180000)
        tap("#goRepeat")
        if p.input_value("#newSeed") != "2042":
            target("#newSeed").fill("2042")
        tap("#evaluate")


@pytest.mark.skipif(not os.getenv("SAT_SIM_TUTORIAL_TEST_URL"), reason="Needs an isolated workbench")
@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("lab", LABS)
def test_real_tutorial_route(browser, lab, width):
    base = os.environ["SAT_SIM_TUTORIAL_TEST_URL"].rstrip("/")
    assert urlsplit(base).hostname in {"127.0.0.1", "localhost", "::1"}
    with browser.new_context(
        viewport={"width": width, "height": 844}, has_touch=width < 500, is_mobile=width < 500
    ) as ctx:
        errors = []
        ctx.on("weberror", lambda event: errors.append(str(event.error)))
        ctx.set_default_timeout(10000)
        course = ctx.new_page()
        course.goto(f"{base}/assets/workbench-tutorial.html#lesson/{LABS[lab]}")
        link = course.locator(f"a[data-lab={lab}]")
        assert "跟着做" in link.inner_text()
        course.click("#following")
        position = course.input_value("#scrub")
        with ctx.expect_page() as popup:
            link.click()
        workbench = popup.value
        workbench.bring_to_front()
        workbench.locator(".satCoach [data-find]").wait_for()
        workbench.click(".satCoach [data-find]")
        _follow_guide(workbench, lab)
        workbench.locator(".satCoach [data-tag]", has_text="跟练完成").wait_for(timeout=120000)
        assert workbench.evaluate("document.body.scrollWidth <= innerWidth")
        workbench.click(".satCoach [data-exit]")
        assert not workbench.locator(".satCoach, [data-sat-target]").count()
        assert "practice=" not in workbench.url
        course.bring_to_front()
        link.filter(has_text="再次跟练").wait_for()
        assert course.input_value("#scrub") == position
        if lab == "offline":
            course.goto(f"{base}/assets/workbench-tutorial.html#lesson/power")
            assert "再次跟练" in link.inner_text()
        course.click("#records")
        assert "工作台实操 1 / 7" in course.inner_text(".recordSummary")
        assert not errors
