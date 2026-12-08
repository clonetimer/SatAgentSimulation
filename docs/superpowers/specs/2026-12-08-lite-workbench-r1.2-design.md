# SatAgentSimulation Lite Workbench R1.2 Design

## Status
Proposed design — awaiting product-owner approval. No R1.2 production implementation is authorized until this design is approved.

## Intent
Build on the frozen R1.1 Lite Workbench release (`v0.7.11`) to make the existing simplified workbench more adaptable during real engineering use. Workspace layout interaction and whole-spacecraft model browsing have equal priority. The objective is not another viewport-only CSS pass: users should be able to arrange the workspace around their task and inspect the spacecraft model more effectively, while retaining the R1.1 responsive behavior and all existing simulation capabilities.

## Users and use cases
- Desktop engineering users who need to allocate more space to the spacecraft model or the subsystem inspector.
- Users who switch between whole-spacecraft overview and detailed equipment inspection.
- Users who return to the workbench and expect their chosen panel arrangement to persist.
- Tablet and mobile users who need the responsive single-column behavior to remain usable.

## Goals
1. Workspace layout: provide an accessible draggable divider between the whole-spacecraft viewport and the inspector; allow the inspector to collapse and expand; provide a restore-default-layout action.
2. Whole-spacecraft interaction: provide predictable zoom-in, zoom-out and fit/reset behavior; preserve the existing view modes and keep callout/device hit regions aligned with the rendered artwork; make selected-device feedback clear.
3. Layout preferences: persist supported panel state and proportions locally; restore them on reload; validate stored values and fall back safely when invalid.
4. Responsive behavior: preserve R1.1 breakpoints and stacked layout on narrow viewports; disable or adapt desktop resizing where two columns are not appropriate.
5. Compatibility: preserve current subsystem navigation, device routes, mission/task creation, live telemetry, telecommand, simulation execution, replay, archive and Windows Lite packaging.

## Non-goals
- No new frontend framework or build system.
- No rewrite of the existing HTML/CSS/JavaScript architecture.
- No changes to Basilisk physics, simulation scheduling, telemetry schemas, telecommand contracts, persistence formats or Run Bundle archives.
- No new simulation features, fault-injection features or mission DSL changes.
- No cloud/account synchronization of layout preferences; R1.2 preferences are local to the browser profile.

## Approaches considered

### A. Extend the existing native HTML/CSS/JavaScript implementation — recommended and selected
Use CSS Grid/Flexbox for the workspace, Pointer Events for divider dragging, keyboard-operable controls for collapse/expand and zoom, and versioned localStorage for layout preferences. Reuse the current model stage, callout layer, subsystem navigation and routing.
- Advantages: smallest dependency and packaging footprint; fits the current Lite architecture; easiest to preserve R1.1 and Windows EXE compatibility.
- Trade-offs: interaction, keyboard behavior, persistence validation and responsive transitions must be implemented and tested explicitly.

### B. Introduce a frontend layout/component framework
Adopt a framework and rebuild the workbench shell around component state.
- Advantages: richer component abstractions and state management.
- Trade-offs: adds dependencies, build/runtime complexity and migration risk; disproportionate for the scoped interactions; weakens the current lightweight standalone packaging model.

**Decision:** A, confirmed by the product owner. Workspace layout interaction and spacecraft model interaction have equal priority.

## Functional design

### 1. Resizable workspace
- Desktop two-column layout exposes a visible divider with a sufficiently large hit target.
- Pointer dragging changes the model/inspector ratio within documented minimum and maximum bounds; neither pane may become unusably narrow.
- Divider supports keyboard adjustment and exposes accessible separator semantics and current value.
- Inspector collapse/expand uses an explicit control; collapsed state leaves the model area the available width.
- Restore-default-layout resets pane ratio and inspector visibility.
- At tablet/mobile widths, the layout follows R1.1 stacked behavior. The desktop divider is hidden or replaced with a suitable stacked-layout control; no horizontal overflow is introduced.

### 2. Whole-spacecraft model browsing
- Zoom in/out and fit/reset controls act on the model presentation only, not on the underlying image/callout coordinate system.
- Existing whole-spacecraft view modes remain available and retain their current meaning.
- Device callouts remain registered to the artwork through zoom and viewport changes; hit targets remain clickable and keyboard reachable.
- Selecting a callout continues to use the existing device/subsystem navigation and makes the selected target visually clear.
- If the current stage is a static image rather than a true 3D scene, R1.2 must describe this honestly as image/model-view interaction; it must not claim arbitrary 3D orbit/pan capability unless the underlying renderer supports it.

### 3. Local layout preferences
- Persist a versioned, namespaced preference record containing only supported UI state (panel ratio, inspector visibility, and model zoom/fit state if appropriate).
- Validate type and bounds when reading; ignore malformed, stale-version or out-of-range values.
- Provide a visible restore-default action.
- Respect browser storage being unavailable or blocked: the workbench remains usable with in-memory defaults and no uncaught error.
- Do not store mission data, telemetry, credentials, session IDs or other sensitive runtime information in this preference record.

## Constraints and implementation boundaries
- Baseline: main includes R1.1 merge and formal Release `workbench-lite-v0.7.11`.
- Work occurs on `feat/lite-workbench-r1.2-workspace-interaction-20261208`; do not modify main directly.
- Primary files expected: `src/sat_sim/web/workbench-v2.html`, `src/sat_sim/web/workbench-v2.css`, `src/sat_sim/web/spacecraft-studio.css`, and the smallest relevant existing model-view JavaScript module. Add focused tests under `tests/`.
- Preserve the R1.1 Lite package manifest and Windows EXE entrypoint.
- Avoid unrelated cleanup and backend changes.

## Acceptance criteria
1. Desktop: divider is draggable; pane widths respect min/max limits; keyboard adjustment works; inspector collapse/expand works; reset restores defaults.
2. Model: zoom in/out and fit/reset work; all existing view modes still work; callouts stay aligned and selectable at all supported zoom levels.
3. Persistence: chosen ratio and visibility survive reload; malformed/out-of-range stored values safely fall back; blocked storage does not break the page.
4. Responsive: all R1.1 viewport cases remain free of horizontal overflow; narrow viewports use the stacked layout and accessible controls.
5. Regression: subsystem navigation, device details, task creation, live telemetry, telecommand, simulation, replay and archive tests remain green.
6. Windows: rebuild the Lite EXE from the same mainline candidate; extracted package serves the homepage, stylesheet and spacecraft artwork; run the interaction smoke checks supported by the packaged environment.
7. Evidence: Chromium tests cover pointer, keyboard, collapse, zoom, persistence and responsive behavior; screenshots at desktop/tablet/mobile; CI artifacts include test report and screenshots.
8. Release: PR review and required checks pass before merge; create a distinct R1.2 Release and publish EXE/source/SHA-256 assets only after acceptance.

## Product-owner decision recorded
- Approach A (native HTML/CSS/JavaScript) selected.
- Workspace layout interaction and whole-spacecraft model interaction have equal priority.

## Open implementation choices
The implementer may choose exact splitter width, min/max pane ratios, zoom increments and storage key/version, provided they are documented in tests and satisfy the acceptance criteria. These are implementation details, not scope changes.
