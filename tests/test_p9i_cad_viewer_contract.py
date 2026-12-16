from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "sat_sim" / "web"


def test_birds_cad_reference_viewer_is_registered_in_scene_page():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="birdsCadViewer"' in html
    assert 'id="birdsCadFile"' in html
    assert 'id="birdsCadTree"' in html
    assert 'id="birdsCadInspector"' in html
    assert '/assets/birds-cad-viewer.js' in html
    assert '"three":"/assets/vendor/globe/three.module.js"' in html


def test_birds_cad_viewer_supports_glb_hierarchy_selection_and_camera_controls():
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    for token in (
        "GLTFLoader", "parseAsync", "gltf.scene", "children",
        "pointerdown", "pointermove", "pointerup", "wheel",
        "data-cad-view", "AxesHelper", "ray.intersectObject", "compileAsync",
    ):
        assert token in source
    assert "BIRDS-4 CAD 参考装配" in source
    assert "Basilisk 仿真卫星实装配置" in source


def test_birds_cad_viewer_does_not_depend_on_external_model_hosting():
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    assert "https://" not in source
    assert "fetch(" not in source


def test_birds_cad_viewer_supports_search_visibility_and_isolation():
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    for token in ("birdsCadSearch", "birdsCadTree", "data-cad-tree-action", "isDescendant", "is-selected", "birds-cad-visibility"):
        assert token in source or token in html
    assert "隔离选中" in html and "恢复全部" in html


def test_viewer_uses_official_gltf_loader_and_meshopt_decoder():
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    vendor = (ROOT / "scripts" / "vendor_scene_assets.py").read_text(encoding="utf-8")
    assert "GLTFLoader" in source and "parseAsync" in source
    assert "setMeshoptDecoder" not in source
    assert "MeshoptDecoder" not in source
    assert "loaders/GLTFLoader.js" in vendor
    assert "meshopt_decoder.module.js" in vendor
    assert "function parse(buf)" not in source
    assert "function build(doc,bin)" not in source


def test_viewer_disposes_textures_and_keeps_selected_ancestors_visible():
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    assert "textures.forEach" in source and "x.dispose()" in source
    assert "isDescendant(n,selectedNode)||isDescendant(selectedNode,n)" in source
    assert "async function load" in source


def test_viewer_has_six_axis_presets_and_double_click_focus():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    for view in ('data-cad-view="x"', 'data-cad-view="-x"', 'data-cad-view="y"', 'data-cad-view="-y"', 'data-cad-view="z"', 'data-cad-view="-z"'):
        assert view in html
    assert "dblclick" in source and "focusNode" in source
    assert "aria-pressed" in source


def test_cad_assembly_tree_populates_children_on_expand_and_searches_matching_paths():
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    assert "wrap.addEventListener('toggle'" in source
    assert "if(populated)return" in source
    assert "makeThreeTree(model,search.value)" in source
    assert "included.has(child)" in source
    assert "setTimeout" in source


def test_cad_viewer_reports_actual_file_read_progress_and_preserves_previous_scene_on_parse_failure():
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    assert "FileReader" in source and "reader.onprogress" in source
    assert "event.loaded/event.total" in source
    assert source.index("const gltf=await parseGlb(buf);clear();") >= 0


def test_viewer_has_distinct_positive_and_negative_z_camera_presets_and_empty_search_state():
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    assert "v==='-z'?Math.PI:0" in source
    assert "没有找到匹配的装配部件" in source
    assert "button.textContent=hasChildren?'选择'" in source


def test_satellite_scene_separates_orbit_and_reference_cad_modes():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    assert 'id="satelliteOrbitMode"' in html
    assert 'data-scene-mode="orbit"' in html and 'data-scene-mode="cad"' in html
    assert 'id="birdsCadViewer" class="birds-cad-viewer" hidden' in html
    assert "function setSceneMode(" in source
    assert "setSceneMode(initialSceneMode,false)" in source
    assert 'data-scene-mode="display"' in html and 'id="displayMode" hidden' in html
    assert "orbitMode.hidden=showing||cad||simulation" in source and "root.hidden=!cad" in source
    assert "displayPanel.hidden=!visible" in source and "switchDisplay(showing)" in source


def test_viewer_exposes_read_only_render_diagnostics_for_geometry_acceptance():
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    assert "function getDiagnostics()" in source
    assert "visible_meshes" in source and "rendered_triangles" in source
    assert "window.BirdsCadViewer={load,clear,fit,select,selectByIndex,setEngineeringReviewData,setViewerVisible,getDiagnostics}" in source
    assert "birds-cad-viewer-ready" in source
    assert "gltf.parser?.associations" in source


def test_scene_editor_title_and_orbit_controls_follow_active_scene_mode():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    css = (WEB / "satellite-scene.css").read_text(encoding="utf-8")
    assert 'id="satelliteSceneTitle"' in html
    assert 'id="satelliteSceneDescription"' not in html
    assert 'class="scene-editor-controls"' in html
    assert 'class="scene-workspace-nav"' in html
    assert "BIRDS-4 参考 CAD" in source
    assert "ADCS 仿真构型" in source
    assert "simulation-geometry-mode" in css
    assert ".p9d-scene-layout.is-cad-mode .satellite-scene-actions{display:none}" in css
    assert "is-cad-mode > .p9d-config-panel" in css
    assert "is-cad-mode .p9d-tree-section" in css


def test_cad_inspector_exposes_reference_occurrence_path_and_transform_without_claiming_as_built():
    source = (WEB / "birds-cad-viewer.js").read_text(encoding="utf-8")
    css = (WEB / "satellite-scene.css").read_text(encoding="utf-8")
    for token in (
        "function renderNodeInspector(", "装配层级路径",
        "几何范围（GLB 根坐标系，m）", "局部变换（父节点坐标）",
        "参考装配根坐标变换", "getWorldPosition", "getWorldQuaternion",
        "尚未审定为航天器 B 系安装锚点或 as-built 实例",
        "getWorldScale", "位置 · GLB 层级单位",
        "四元数 · w,x,y,z", "包围盒 XYZ",
    ):
        assert token in source
    assert ".birds-cad-inspector-section" in css
    assert "BIRDS-4 CAD 参考装配" in source
