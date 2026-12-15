# R1.2 Workspace Layout Interaction Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add accessible desktop pane resizing, inspector collapse/expand, reset-to-default and validated local persistence to the existing Lite whole-spacecraft workspace.

**Architecture:** Extend the current `#wholeOverview.columns` grid and `#inspector` using native CSS Grid and Pointer Events. Keep state in a small focused browser module, expose it through the existing page script loading sequence, and persist only versioned layout preferences in localStorage.

**Tech Stack:** Native HTML, CSS Grid/Flexbox, Pointer Events, vanilla JavaScript, pytest and Playwright Chromium.

**Spec:** `docs/superpowers/specs/2026-12-08-lite-workbench-r1.2-design.md`

## Global Constraints
- Baseline is main with R1.1 Release `workbench-lite-v0.7.11`.
- Do not add a frontend framework or build system.
- Do not change simulation, telemetry, telecommand, archive or Run Bundle contracts.
- Preserve R1.1 six-viewport responsive behavior.
- Work only on `feat/lite-workbench-r1.2-workspace-interaction-20261208`.

## Review Focus
- Narrow desktop viewport where minimum pane widths cannot both fit: switch to stacked layout without horizontal overflow.
- Pointer drag outside the divider or pointer cancellation: release capture and do not leave a stuck drag state.
- Keyboard-only use: splitter and collapse/reset controls remain operable and announce state.
- Malformed, stale-version, out-of-range or unavailable localStorage: ignore safely and use defaults.
- Reload after inspector collapse or resize: restore only supported layout state, never session or mission data.

---

### Task 1: Workspace layout contract tests

**Files:**
- Test: `tests/test_lite_workbench_workspace_layout.py`
- Test: `tests/test_lite_workbench_workspace_browser.py`

**Interfaces:**
- The browser module will expose `window.liteWorkspaceLayout` with `getState()`, `setRatio(ratio)`, `setInspectorCollapsed(collapsed)`, and `reset()`.

- [ ] Write failing contract tests asserting a separator exists, is keyboard-focusable, has `role=separator`, exposes orientation and value bounds, and collapse/reset controls have accessible names.
- [ ] Run the focused tests and verify expected failures against current markup.
- [ ] Add browser fixture coverage for the six R1.1 viewport sizes and ensure existing R1.1 CSS still has no horizontal overflow.
- [ ] Run focused tests and record the expected failing assertions before implementation.

### Task 2: Accessible resizable workspace shell

**Files:**
- Modify: `src/sat_sim/web/workbench-v2.html` at `#wholeOverview`
- Modify: `src/sat_sim/web/spacecraft-studio.css`
- Test: `tests/test_lite_workbench_workspace_browser.py`

**Interfaces:**
- Separator: `#workspaceSplitter`, `role="separator"`, `aria-orientation="vertical"`, `aria-valuemin`, `aria-valuemax`, `aria-valuenow`, keyboard support for ArrowLeft/ArrowRight/Home/End.
- Controls: `#toggleInspector`, `#resetWorkspaceLayout`.

- [ ] Add failing Chromium tests for pointer drag, keyboard adjustment, collapse, expand, reset, minimum/maximum ratio clamping and stacked breakpoint behavior.
- [ ] Run the browser tests and verify they fail because controls and interactions do not exist.
- [ ] Implement CSS Grid ratio through a custom property on `#wholeOverview`; use Pointer Events with pointer capture and a documented ratio range of 0.35–0.78, default 0.68.
- [ ] Implement collapse/expand without removing the model viewport or subsystem navigation.
- [ ] Implement keyboard adjustment in 0.02 increments; Home/End select the supported ratio bounds.
- [ ] Run focused Chromium tests and verify all interaction assertions pass.

### Task 3: Versioned local layout preferences

**Files:**
- Create: `src/sat_sim/web/workspace-layout.js`
- Modify: `src/sat_sim/web/workbench-v2.html` script order
- Test: `tests/test_lite_workbench_workspace_browser.py`

**Interfaces:**
- `window.liteWorkspaceLayout.getState() -> { ratio: number, inspectorCollapsed: boolean }`
- `window.liteWorkspaceLayout.setRatio(ratio: number) -> void`
- `window.liteWorkspaceLayout.setInspectorCollapsed(collapsed: boolean) -> void`
- `window.liteWorkspaceLayout.reset() -> void`
- Storage key: `satagent.lite.workspace-layout.v1`.

- [ ] Write failing tests for persistence after reload, malformed JSON, unsupported version, out-of-range ratio and storage access throwing.
- [ ] Verify the tests fail before implementation.
- [ ] Implement strict parsing, ratio clamping/default fallback and guarded storage reads/writes; storage failure must not block the UI.
- [ ] Verify persistence and fallback tests pass.
- [ ] Add `workspace-layout.js` to the Lite package `LITE_FILES` manifest in `scripts/lite_workbench/build.py` and test package inclusion.

### Task 4: Workspace regression and evidence

**Files:**
- Modify: `.github/workflows/lite-workbench-responsive.yml` or add a focused workspace workflow if isolation is needed.
- Test: workspace layout and browser tests.

- [ ] Run all workspace tests plus existing R1.1 responsive tests.
- [ ] Capture desktop, tablet and mobile screenshots.
- [ ] Verify subsystem navigation and inspector content remain intact after resize/collapse/reload.
- [ ] Verify Windows package serves the new module and its controls initialize.
- [ ] Commit the independently tested workspace deliverable.

