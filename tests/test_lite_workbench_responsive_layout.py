from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "sat_sim" / "web"


def test_lite_whole_spacecraft_homepage_uses_full_viewport_layout():
    html = (WEB / "workbench-v2.html").read_text(encoding="utf-8")
    css = (WEB / "spacecraft-studio.css").read_text(encoding="utf-8")
    assert 'id="wholeCraftStage"' in html
    assert 'id="wholeCraftCallouts"' in html
    assert 'id="systemRail"' in html
    assert "main:has(#model:not([hidden]))" in css
    assert "width: 100%;" in css
    assert "max-width: none;" in css
    assert "min-height: 100dvh;" in css


def test_lite_whole_spacecraft_layout_keeps_artwork_and_callouts_together():
    css = (WEB / "spacecraft-studio.css").read_text(encoding="utf-8")
    assert "#model #wholeCraftStage" in css
    assert "#model #wholeCraftStage #craft" in css
    assert "align-self: stretch;" in css
    assert "object-fit: fill;" in css
    assert "#wholeCraftCallouts" in css


def test_lite_whole_spacecraft_layout_has_tablet_and_mobile_fallbacks():
    css = (WEB / "spacecraft-studio.css").read_text(encoding="utf-8")
    assert "@media (max-width: 1100px) and (min-width: 761px)" in css
    assert "@media (max-width: 760px)" in css
    assert "@media (max-width: 420px)" in css
