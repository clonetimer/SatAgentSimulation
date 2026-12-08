from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "sat_sim" / "web"


def test_lite_workbench_homepage_adapts_to_desktop_tablet_and_mobile():
    playwright = pytest.importorskip("playwright.sync_api")
    executable = os.environ.get("SAT_SIM_BROWSER_EXECUTABLE")
    if not executable or not Path(executable).is_file():
        pytest.skip("Set SAT_SIM_BROWSER_EXECUTABLE to the installed Chromium executable")

    base_css = (WEB / "workbench-v2.css").read_text(encoding="utf-8")
    studio_css = (WEB / "spacecraft-studio.css").read_text(encoding="utf-8")
    image = base64.b64encode((WEB / "spacecraft-structure.webp").read_bytes()).decode("ascii")
    html = f"""<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>{base_css}</style>
<style>{studio_css}</style>
<header><strong>卫星仿真工作台</strong><nav><button>卫星浏览</button><button>任务库</button></nav></header>
<main>
<section id="model">
  <div class="heading">
    <div><h1 id="modelTitle">整星工作台</h1></div>
    <div class="actions"><button>模型配置</button><button>创建仿真</button></div>
  </div>
  <div id="wholeOverview" class="columns">
    <article class="viewport">
      <div class="viewport-head"><strong>整星数字样机</strong><div id="aspectControls"><button>外观</button><button>剖视</button><button>俯视</button></div></div>
      <div class="stage" id="wholeCraftStage">
        <img id="craft" src="data:image/webp;base64,{image}" alt="整星内部与太阳翼结构示意图">
        <div id="wholeCraftCallouts"><span class="craft-marker"><button class="craft-callout">天线</button></span></div>
      </div>
      <div class="caption"><span>结构示意</span><button>整星组成</button></div>
      <div id="subsystems"><h2>分系统导航</h2><div id="systemRail"><button>姿态</button><button>推进</button><button>电源</button><button>热控</button><button>载荷</button><button>通信</button></div></div>
    </article>
    <aside id="inspector"><div id="systemDetail"><h2>姿态控制分系统</h2><div class="studio-equipment"><button>控制力矩陀螺</button><button>惯性测量单元</button><button>磁强计</button><button>磁力矩器</button></div></div></aside>
  </div>
</section>
</main>
</html>"""

    evidence = Path(os.environ.get("SAT_SIM_EVIDENCE_DIR", "test-results"))
    evidence.mkdir(parents=True, exist_ok=True)
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            executable_path=executable,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="zh-CN")
            page.set_content(html, wait_until="load")
            page.wait_for_function(
                '''() => {
                    const image = document.querySelector('#craft');
                    return image && image.complete && image.naturalWidth > 0;
                }'''
            )

            for width, height in (
                (1920, 1080),
                (1440, 900),
                (1280, 800),
                (1024, 768),
                (768, 1024),
                (390, 844),
            ):
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate(
                    "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
                )
                metrics = page.evaluate(
                    '''() => {
                        const rect = selector => {
                            const r = document.querySelector(selector).getBoundingClientRect();
                            return {x:r.x, y:r.y, width:r.width, height:r.height,
                                    right:r.right, bottom:r.bottom};
                        };
                        return {
                            viewportWidth: window.innerWidth,
                            documentWidth: document.documentElement.scrollWidth,
                            main: rect('main'),
                            overview: rect('#wholeOverview'),
                            stage: rect('#wholeCraftStage'),
                            image: rect('#craft'),
                            callouts: rect('#wholeCraftCallouts'),
                            inspector: rect('#inspector'),
                        };
                    }'''
                )
                page.screenshot(path=str(evidence / f"lite-r1.1-{width}x{height}.png"), full_page=True)
                assert metrics["documentWidth"] <= metrics["viewportWidth"] + 1, (width, metrics)
                assert metrics["main"]["width"] >= width * 0.95, (width, metrics)
                assert metrics["stage"]["width"] > 0 and metrics["stage"]["height"] > 0, (width, metrics)
                assert abs(metrics["stage"]["width"] / metrics["stage"]["height"] - 2) < 0.02, (width, metrics)
                for layer in ("image", "callouts"):
                    assert abs(metrics[layer]["x"] - metrics["stage"]["x"]) <= 1, (width, metrics)
                    assert abs(metrics[layer]["y"] - metrics["stage"]["y"]) <= 1, (width, metrics)
                    assert abs(metrics[layer]["width"] - metrics["stage"]["width"]) <= 1, (width, metrics)
                    assert abs(metrics[layer]["height"] - metrics["stage"]["height"]) <= 1, (width, metrics)

                if width > 900:
                    assert metrics["inspector"]["x"] > metrics["stage"]["x"], (width, metrics)
                    assert metrics["overview"]["height"] >= height * 0.65, (width, metrics)
                else:
                    assert abs(metrics["inspector"]["x"] - metrics["stage"]["x"]) <= 1, (width, metrics)
                    assert metrics["inspector"]["y"] >= metrics["stage"]["bottom"] - 1, (width, metrics)
        finally:
            browser.close()
