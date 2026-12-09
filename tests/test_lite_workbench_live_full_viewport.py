"""Regression contract: live monitor must not inherit the old 1390px main ceiling."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "sat_sim" / "web"


def test_live_monitor_uses_full_viewport_shell():
    html = (WEB / "workbench-v2.html").read_text(encoding="utf-8")
    css = (WEB / "spacecraft-studio.css").read_text(encoding="utf-8")
    assert 'id="liveWorkspace"' in html
    assert 'id="liveMonitor"' in html
    assert 'main:has(#liveWorkspace:not([hidden]))' in css
    live_rule = css.rsplit('main:has(#liveWorkspace:not([hidden]))', 1)[1].split('}', 1)[0]
    assert 'width: 100%' in live_rule
    assert 'max-width: none' in live_rule
    assert '#liveMonitor .live-primary-display.is-overview' in css
    assert '@media (max-width: 900px)' in css


def test_live_monitor_chromium_viewport_geometry(tmp_path):
    import os
    import pytest
    pw = pytest.importorskip("playwright.sync_api")
    executable = os.environ.get("SAT_SIM_BROWSER_EXECUTABLE")
    if not executable or not Path(executable).is_file():
        pytest.skip("Chromium executable unavailable")
    base = (WEB / "workbench-v2.css").read_text(encoding="utf-8")
    studio = (WEB / "spacecraft-studio.css").read_text(encoding="utf-8")
    # Use the real product DOM rather than a synthetic replacement page.
    import re
    html = (WEB / "workbench-v2.html").read_text(encoding="utf-8")
    html = re.sub(r"<script\\b[^>]*>[\\s\\S]*?</script>", "", html, flags=re.I)
    html = re.sub(r"<link\\b[^>]*rel=[\\\"']stylesheet[\\\"'][^>]*>", "", html, flags=re.I)
    html = html.replace('<section id="model">', '<section id="model" hidden>')
    html = html.replace('<section id="liveWorkspace" hidden>', '<section id="liveWorkspace">')
    overview = """<div class="live-primary-display is-overview">
      <div class="live-flight"><div class="live-flight-visuals is-combined">
      <section><div class="live-earth"></div></section>
      <section><div class="live-attitude-3d"></div></section>
      </div></div><aside class="live-overview-status">状态</aside></div>"""
    html = html.replace('<section id="liveMonitor" aria-label="整星运行与遥测"></section>',
                        '<section id="liveMonitor" aria-label="整星运行与遥测">' + overview + '</section>')
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable, headless=True, args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport={"width": 1920, "height": 1080})
            page.set_content(html)
            page.add_style_tag(content=base)
            page.add_style_tag(content=studio)
            measurements = page.evaluate("""() => {
              const main = document.querySelector('main').getBoundingClientRect();
              const live = document.querySelector('#liveMonitor').getBoundingClientRect();
              return {mainWidth:main.width, liveWidth:live.width, viewport:innerWidth,
                overflow:document.documentElement.scrollWidth > innerWidth+1};
            }""")
            assert measurements["mainWidth"] >= measurements["viewport"] * 0.98, measurements
            assert measurements["liveWidth"] >= measurements["viewport"] * 0.90, measurements
            assert not measurements["overflow"], measurements
            evidence_dir = Path(os.environ.get("SAT_SIM_EVIDENCE_DIR", str(tmp_path)))
            evidence_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(evidence_dir / "live-full-viewport-desktop.png"), full_page=True)
            for width, height in ((1280, 800), (768, 1024), (390, 844)):
                page.set_viewport_size({"width":width,"height":height})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                if width in (768, 390):
                    page.screenshot(path=str(evidence_dir / f"live-full-viewport-{width}x{height}.png"), full_page=True)
        finally:
            browser.close()
