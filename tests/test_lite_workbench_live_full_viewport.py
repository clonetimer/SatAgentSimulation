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
    live_rule = css.split('main:has(#liveWorkspace:not([hidden]))', 1)[1].split('}', 1)[0]
    assert 'width: 100%' in live_rule
    assert 'max-width: none' in live_rule
    assert '#liveMonitor .live-primary-display.is-overview' in css
    assert '@media (max-width: 900px)' in css
