# R1.2 Spacecraft Model Interaction Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Improve whole-spacecraft model browsing with zoom, fit/reset, view-mode continuity and reliable device callout selection without changing the underlying spacecraft artwork coordinate system.

**Architecture:** Extend the existing `#wholeCraftStage`, `#craft` and `#wholeCraftCallouts` presentation layer. Apply zoom as a shared transform to the artwork and callout overlay inside a clipped viewport, preserving the image's intrinsic coordinate system and existing percentage-based callout positions. Keep view selection and device navigation in the current `spacecraft-studio.js` flow.

**Tech Stack:** Native HTML/CSS/JavaScript, CSS transforms, Pointer/keyboard events, pytest and Playwright Chromium.

**Spec:** `docs/superpowers/specs/2026-12-08-lite-workbench-r1.2-design.md`

## Global Constraints
- Baseline is main with R1.1 Release `workbench-lite-v0.7.11`.
- No frontend framework or new build system.
- Do not claim arbitrary 3D orbit/pan: current whole-spacecraft main view is a static WebP with overlay callouts. R1.2 delivers 2D model-image zoom/fit and device selection.
- Preserve existing outside/inside/top view controls and callout navigation.
- Do not change simulation, telemetry, telecommand or archive contracts.
- Work only on `feat/lite-workbench-r1.2-workspace-interaction-20261208`.

## Review Focus
- Zoom transform must not alter callout percentage coordinate mapping.
- Fit/reset must account for both 2:1 cutaway and 1350:691 outer artwork ratios.
- Repeated zoom must clamp to documented limits and not accumulate floating-point drift.
- Switching view modes while zoomed must reset or recompute fit deterministically.
- Keyboard activation and touch input must remain available; callout hit targets must remain selectable.

---

### Task 1: Model interaction contract tests

**Files:**
- Test: `tests/test_lite_workbench_model_interaction.py`
- Test: `tests/test_lite_workbench_model_browser.py`

**Interfaces:**
- `window.liteSpacecraftModel.getState() -> { scale: number }`
- `window.liteSpacecraftModel.zoomIn() -> void`
- `window.liteSpacecraftModel.zoomOut() -> void`
- `window.liteSpacecraftModel.fit() -> void`

- [ ] Write failing tests for zoom controls, min/max clamping, fit/reset, view-mode switch behavior and callout selection at non-unit zoom.
- [ ] Run tests and confirm expected failures against current UI.
- [ ] Add geometry assertions proving artwork and callout overlay share identical transformed bounds and callout click routes to the existing device.
- [ ] Run focused tests and preserve the failing baseline evidence.

### Task 2: Shared model viewport and controls

**Files:**
- Modify: `src/sat_sim/web/workbench-v2.html` around `#wholeCraftStage`
- Modify: `src/sat_sim/web/spacecraft-studio.css`
- Create: `src/sat_sim/web/spacecraft-model-interaction.js`
- Modify: `src/sat_sim/web/workbench-v2.html` script order

**Interfaces:**
- Controls: `#modelZoomOut`, `#modelZoomIn`, `#modelFit`.
- Public API: `window.liteSpacecraftModel` as defined in Task 1.
- Scale bounds: 1.0–2.5; default 1.0; fit sets 1.0.
- Shared transform applies to image and `#wholeCraftCallouts` together; callout coordinates remain percentages of the source image.

- [ ] Implement failing browser tests before adding controls.
- [ ] Implement a shared transform wrapper/inner layer so image and callouts scale together while the viewport clips overflow.
- [ ] Implement zoom controls with 0.25 increments, bounded to 1.0–2.5, and fit/reset to 1.0.
- [ ] Ensure outside/inside/top view changes reset to fit and update existing `aria-pressed` states correctly.
- [ ] Verify geometry and callout interaction at scale 1.0, 1.5 and 2.5.

### Task 3: Selection feedback and accessibility

**Files:**
- Modify: `src/sat_sim/web/spacecraft-studio.js`
- Modify: `src/sat_sim/web/spacecraft-studio.css`
- Test: `tests/test_lite_workbench_model_browser.py`

- [ ] Add failing tests for selected callout state, visible focus, keyboard activation and route preservation.
- [ ] Implement selected-device visual state using existing selected subsystem/device identity; avoid duplicate selection state.
- [ ] Add accessible labels and status feedback without changing route semantics.
- [ ] Verify selecting each callout continues to open its existing subsystem/equipment detail.

### Task 4: Model interaction regression and evidence

**Files:**
- Modify: `.github/workflows/lite-workbench-responsive.yml` or add focused model-interaction workflow if isolation is needed.
- Test: model interaction and existing R1.1 responsive tests.

- [ ] Run model interaction tests and the full R1.1 six-viewport regression.
- [ ] Capture screenshots at fit, intermediate zoom and maximum zoom for desktop/tablet.
- [ ] Verify image/callout geometry and no horizontal page overflow.
- [ ] Verify Lite package manifest includes the new JS module and Windows EXE serves it.
- [ ] Commit the independently tested model interaction deliverable.

