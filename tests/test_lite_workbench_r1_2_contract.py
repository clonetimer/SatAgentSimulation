from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "sat_sim" / "web"


def test_workspace_exposes_accessible_splitter_and_controls():
    html = (WEB / "workbench-v2.html").read_text(encoding="utf-8")
    assert 'id="workspaceSplitter"' in html
    assert 'role="separator"' in html
    assert 'id="toggleInspector"' in html
    assert 'id="resetWorkspaceLayout"' in html


def test_workspace_layout_module_is_loaded_and_packaged():
    html = (WEB / "workbench-v2.html").read_text(encoding="utf-8")
    build = (ROOT / "scripts" / "lite_workbench" / "build.py").read_text(encoding="utf-8")
    assert 'workspace-layout.js' in html
    assert '"workspace-layout.js"' in build


def test_model_interaction_controls_and_module_are_present():
    html = (WEB / "workbench-v2.html").read_text(encoding="utf-8")
    build = (ROOT / "scripts" / "lite_workbench" / "build.py").read_text(encoding="utf-8")
    assert 'id="modelZoomIn"' in html
    assert 'id="modelZoomOut"' in html
    assert 'id="modelFit"' in html
    assert 'spacecraft-model-interaction.js' in html
    assert '"spacecraft-model-interaction.js"' in build
