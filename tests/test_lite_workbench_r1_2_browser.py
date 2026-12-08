from __future__ import annotations

import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "sat_sim" / "web"


def test_workspace_and_model_interactions_in_chromium(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    executable = os.environ.get("SAT_SIM_BROWSER_EXECUTABLE")
    if not executable or not Path(executable).is_file():
        pytest.skip("Set SAT_SIM_BROWSER_EXECUTABLE to installed Chromium")

    css = (WEB / "workbench-v2.css").read_text(encoding="utf-8")
    studio_css = (WEB / "spacecraft-studio.css").read_text(encoding="utf-8")
    workspace_js = (WEB / "workspace-layout.js").read_text(encoding="utf-8") if (WEB / "workspace-layout.js").exists() else ""
    model_js = (WEB / "spacecraft-model-interaction.js").read_text(encoding="utf-8") if (WEB / "spacecraft-model-interaction.js").exists() else ""
    html = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>{css}</style><style>{studio_css}</style>
<header><strong>卫星仿真工作台</strong></header><main><section id="model">
<div class="heading"><h1>整星工作台</h1></div>
<div id="wholeOverview" class="columns">
<article class="viewport"><div class="viewport-head"><strong>整星数字样机</strong>
<div id="aspectControls"><button id="assembledView" aria-pressed="false">外观</button><button id="insideView" aria-pressed="true">剖视</button><button id="topView" aria-pressed="false">俯视</button></div>
<div class="actions"><button id="modelZoomOut" aria-label="缩小模型">−</button><button id="modelFit" aria-label="适应窗口">适应窗口</button><button id="modelZoomIn" aria-label="放大模型">+</button></div></div>
<div class="stage" id="wholeCraftStage"><div id="modelTransform"><img id="craft" src="data:image/gif;base64,R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs=" alt="整星模型"><div id="wholeCraftCallouts"><button id="deviceCallout" class="craft-callout">天线</button></div></div></div>
<div id="subsystems">分系统导航</div></article>
<div id="workspaceSplitter" role="separator" tabindex="0" aria-label="调整模型与设备面板宽度" aria-orientation="vertical" aria-valuemin="35" aria-valuemax="78" aria-valuenow="68"></div>
<aside id="inspector"><div id="systemDetail">设备详情</div></aside></div>
<div class="actions"><button id="toggleInspector" aria-expanded="true">折叠设备面板</button><button id="resetWorkspaceLayout">恢复默认布局</button></div>
</section></main></html>"""

    html = html.replace("</html>", f"<script>{workspace_js}</script><script>{model_js}</script></html>")

    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=executable, args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.add_init_script(workspace_js + "\n" + model_js)
            page.route("http://r12.test/**", lambda route: route.fulfill(status=200, content_type="text/html", body=html))
            page.goto("http://r12.test/", wait_until="load")
            assert page.evaluate("Boolean(window.liteWorkspaceLayout && window.liteSpacecraftModel)")
            splitter = page.locator("#workspaceSplitter")
            splitter.focus()
            page.keyboard.press("ArrowRight")
            assert splitter.get_attribute("aria-valuenow") == "70"
            page.locator("#toggleInspector").click()
            assert page.locator("#inspector").is_hidden()
            page.locator("#toggleInspector").click()
            assert not page.locator("#inspector").is_hidden()
            page.locator("#resetWorkspaceLayout").click()
            assert splitter.get_attribute("aria-valuenow") == "68"
            box = splitter.bounding_box()
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + 20)
            page.mouse.down()
            page.mouse.move(box["x"] + box["width"] / 2 + 120, box["y"] + 20)
            page.mouse.up()
            assert 35 <= int(splitter.get_attribute("aria-valuenow")) <= 78
            page.locator("#resetWorkspaceLayout").click()
            assert splitter.get_attribute("aria-valuenow") == "68"
            page.locator("#modelZoomIn").click()
            assert page.evaluate("window.liteSpacecraftModel.getState().scale") == 1.25
            page.locator("#modelZoomIn").click()
            assert page.evaluate("window.liteSpacecraftModel.getState().scale") == 1.5
            page.locator("#modelZoomOut").click()
            assert page.evaluate("window.liteSpacecraftModel.getState().scale") == 1.25
            page.locator("#modelFit").click()
            assert page.evaluate("window.liteSpacecraftModel.getState().scale") == 1
            assert page.locator("#modelZoomOut").is_disabled()
            page.locator("#deviceCallout").click()
            assert page.locator("#deviceCallout").get_attribute("aria-pressed") == "true"
            assert page.evaluate("JSON.parse(localStorage.getItem('satagent.lite.workspace-layout.v1')).ratio") == 68
            page.reload()
            assert page.evaluate("window.liteWorkspaceLayout.getState().ratio") == 68
            page.evaluate("localStorage.setItem('satagent.lite.workspace-layout.v1', '{bad json')")
            page.reload()
            assert page.evaluate("window.liteWorkspaceLayout.getState().ratio") == 68
            page.evaluate("localStorage.setItem('satagent.lite.workspace-layout.v1', JSON.stringify({version:1,ratio:99,inspectorCollapsed:false}))")
            page.reload()
            assert page.evaluate("window.liteWorkspaceLayout.getState().ratio") == 68
            for width, height in ((1920,1080),(1440,900),(1280,800),(1024,768),(768,1024),(390,844)):
                page.set_viewport_size({"width":width,"height":height})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        finally:
            browser.close()
