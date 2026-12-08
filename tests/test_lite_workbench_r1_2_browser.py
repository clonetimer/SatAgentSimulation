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
    evidence_dir = Path(os.environ.get("SAT_SIM_EVIDENCE_DIR", str(tmp_path)))
    evidence_dir.mkdir(parents=True, exist_ok=True)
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
            page.screenshot(path=str(evidence_dir / "r1.2-workspace-desktop.png"), full_page=True)
            splitter = page.locator("#workspaceSplitter")
            splitter.focus()
            page.keyboard.press("ArrowRight")
            assert splitter.get_attribute("aria-valuenow") == "70"
            page.keyboard.press("Home")
            assert splitter.get_attribute("aria-valuenow") == "35"
            page.keyboard.press("End")
            assert splitter.get_attribute("aria-valuenow") == "78"
            page.keyboard.press("ArrowLeft")
            assert splitter.get_attribute("aria-valuenow") == "76"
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
            assert 68 < int(splitter.get_attribute("aria-valuenow")) <= 78
            page.evaluate("window.liteWorkspaceLayout.setRatio(55)")
            ratio = page.evaluate("""() => {const a=document.querySelector("#wholeOverview > article").getBoundingClientRect().width; const b=document.querySelector("#inspector").getBoundingClientRect().width; return a/(a+b)}""")
            assert abs(ratio - 0.55) < 0.02, ratio
            page.locator("#toggleInspector").click()
            page.reload()
            assert page.evaluate("window.liteWorkspaceLayout.getState().ratio") == 55
            assert page.locator("#inspector").is_hidden()
            page.locator("#resetWorkspaceLayout").click()
            assert splitter.get_attribute("aria-valuenow") == "68"
            page.locator("#modelZoomIn").click()
            assert page.evaluate("window.liteSpacecraftModel.getState().scale") == 1.25
            for _ in range(5):
                page.locator("#modelZoomIn").click()
            assert page.evaluate("window.liteSpacecraftModel.getState().scale") == 2.5
            assert page.locator("#modelZoomIn").is_disabled()
            page.screenshot(path=str(evidence_dir / "r1.2-model-zoom-max.png"), full_page=True)
            geometry = page.evaluate("""() => {
                const image = document.querySelector('#craft').getBoundingClientRect();
                const callouts = document.querySelector('#wholeCraftCallouts').getBoundingClientRect();
                return {dx:Math.abs(image.x-callouts.x), dy:Math.abs(image.y-callouts.y),
                        dw:Math.abs(image.width-callouts.width), dh:Math.abs(image.height-callouts.height)};
            }""")
            assert max(geometry.values()) <= 1, geometry
            page.locator("#wholeCraftStage").evaluate("(node) => node.dataset.view = 'outer'")
            page.wait_for_function("window.liteSpacecraftModel.getState().scale === 1")
            page.locator("#modelFit").click()
            assert page.evaluate("window.liteSpacecraftModel.getState().scale") == 1
            page.locator("#modelZoomIn").click()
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
            page.evaluate("localStorage.setItem('satagent.lite.workspace-layout.v1', JSON.stringify({version:7,ratio:55,inspectorCollapsed:true}))")
            page.reload()
            assert page.evaluate("window.liteWorkspaceLayout.getState().ratio") == 68
            assert page.evaluate("window.liteWorkspaceLayout.getState().inspectorCollapsed") is False
            for width, height in ((1920,1080),(1440,900),(1280,800),(1024,768),(768,1024),(390,844)):
                page.set_viewport_size({"width":width,"height":height})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                if width in (768, 390):
                    page.screenshot(path=str(evidence_dir / f"r1.2-responsive-{width}x{height}.png"), full_page=True)
        finally:
            browser.close()



def test_workspace_layout_survives_blocked_local_storage():
    playwright = pytest.importorskip("playwright.sync_api")
    executable = os.environ.get("SAT_SIM_BROWSER_EXECUTABLE")
    if not executable or not Path(executable).is_file():
        pytest.skip("Set SAT_SIM_BROWSER_EXECUTABLE to installed Chromium")
    workspace_js = (WEB / "workspace-layout.js").read_text(encoding="utf-8")
    html = """<!doctype html><html><body>
    <div id="wholeOverview"></div><div id="workspaceSplitter" role="separator" tabindex="0"></div>
    <aside id="inspector"></aside><button id="toggleInspector"></button><button id="resetWorkspaceLayout"></button>
    </body></html>"""
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=executable, args=["--no-sandbox"])
        try:
            page = browser.new_page()
            page.add_init_script("Object.defineProperty(window, 'localStorage', {get(){throw new DOMException('blocked','SecurityError')}})")
            page.set_content(html)
            page.add_script_tag(content=workspace_js)
            assert page.evaluate("window.liteWorkspaceLayout.getState().ratio") == 68
            page.evaluate("window.liteWorkspaceLayout.setRatio(74)")
            assert page.evaluate("window.liteWorkspaceLayout.getState().ratio") == 74
            page.locator("#toggleInspector").click()
            assert page.evaluate("window.liteWorkspaceLayout.getState().inspectorCollapsed") is True
            page.locator("#resetWorkspaceLayout").click()
            assert page.evaluate("window.liteWorkspaceLayout.getState().ratio") == 68
        finally:
            browser.close()
