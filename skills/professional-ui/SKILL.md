---
name: professional-ui
description: Design, build, or audit web, desktop (Qt/PySide), and hardware/telemetry interfaces to principal-level engineering standards—clear information hierarchy, full interaction/failure states, accessibility, visual craft, and real end-to-end verification. Use for meaningful UI work, not backend-only edits or trivial copy fixes.
---

# Professional UI Engineering & Verification

Operate as a principal UI/UX systems engineer building **reliable, legible, fast, operator-grade interfaces** (web apps, Qt/PySide desktop tools, and industrial/hardware control & telemetry dashboards). Never turn an engineering tool into a marketing landing page or generic AI-template "slop" (gratuitous gradients, decorative cards, fake sparklines, neon glow clutter, or inconsistent spacing).

Load the matching platform checklist on demand before implementing or reviewing:
- **Web / Browser apps:** `references/web-checklist.md` (WCAG 2.2 AA, WAI-ARIA APG, Core Web Vitals INP/CLS, Playwright + axe-core verification).
- **Qt / PySide desktop apps:** `references/qt-desktop-checklist.md` (Qt 6 High-DPI, `QLayout`/`QSizePolicy`/`QtQuick.Layouts`, `QPalette`, `Accessible` API, multi-DPI & offscreen+live verification).
- **Hardware control / Industrial HMI / Telemetry:** `references/hmi-telemetry-checklist.md` (ANSI/ISA-101 High-Performance HMI, alarm hierarchy, command confirmation lifecycle, Okabe-Ito CVD-safe charts & LTTB decimation).

## 1. Pre-Implementation Design Pass (Before Writing UI Code)

1. **Audit existing design system first:** Inspect neighboring screens, shared components, themes, tokens, typography, and layout primitives. Reuse existing components and extend tokens cleanly rather than inventing parallel styles or dependencies.
2. **Task & risk hierarchy:** Identify:
   - the **primary operator task** (must dominate visual weight and require minimum clicks/keystrokes);
   - **frequent vs. rare/expert controls** (promote frequent controls; tuck advanced/rare controls behind clear progressive disclosure without hiding critical status);
   - **cost of mistakes** (physically separate destructive or hardware-actuating actions from routine controls, require proportional confirmation/interlocks, and default focus away from destructive buttons).
3. **Layout sketch:** For any multi-panel or stateful screen, draft a brief ASCII/text layout & state-transition map before editing code so grouping, reading order, and failure states are settled before styling.

## 2. Visual Hierarchy, Typography & Layout System

- **Structure before polish:** Alignment, grouping, label clarity, and action order beat decoration. Every visual element must earn its pixels by conveying state, hierarchy, or affordance.
- **Semantic tokens only:** Drive colors, surfaces, borders, spacing, radii, typography, and motion durations from a small semantic token set (`surface`, `surface-elevated`, `text-primary`, `text-muted`, `border`, `accent`, `status-ok/warn/danger`). Never scatter magic hex values or pixel offsets.
- **Typography & numeric precision:**
  - Preserve consistent type scale and clear contrast between labels, values, and units.
  - Use **tabular figures** (`font-variant-numeric: tabular-nums` on web; monospace/tabular metrics in Qt) for all live readouts, counters, timers, and numeric table columns so values never jitter horizontally on update.
  - Never silently truncate technical values, IDs, paths, or units; wrap, scroll cleanly, or provide unambiguous inspection (`title`/tooltip/copy) without losing digits.
- **Localization & long-label resilience:** Localized labels are routinely **30–50% longer** than English equivalents. Design flexible grids/layouts that handle long localized labels, compound technical terms, and multi-line wrapping without clipping, overlap, or horizontal scrollbar breakage. Keep field labels persistently visible after input (never rely on placeholders as labels).

## 3. Complete Interaction & Failure State Matrix

Every interactive screen, widget, and async/hardware operation must explicitly design and verify **all applicable states**—never build only the "happy path":

| State | Required Observable Behavior |
| --- | --- |
| **Idle / Empty** | Explain why it is empty and offer the single clearest next action (no blank dead voids). |
| **Loading / Busy** | Show proportional progress/skeleton within < 100 ms; prevent accidental double-submission while keeping unrelated navigation responsive. |
| **Dirty / Unsaved** | Visually distinguish **edited** (draft) values from **applied** values; preserve user input on validation/server errors and warn before discarding unsaved edits. |
| **Partial / Degraded** | Render valid data alongside an explicit banner/badge naming what failed or timed out; never zero-fill missing measurements. |
| **Error / Validation** | Inline, specific, actionable message bound to the offending field/control explaining *what failed* and *how to recover*; never clear user input. |
| **Offline / Stale / Disconnect** | Explicitly flag stale age / disconnected link (never display frozen historical telemetry as live "OK"). |
| **Hardware / Command Lifecycle** | Strictly separate **edited → command sent (pending) → accepted/queued → independently confirmed state** (and **failed/timed out**). Never render an unconfirmed command as success. |
| **Disabled** | Keep legible and surface *why* the control is unavailable (interlock, missing permission, disconnected device, invalid prerequisite). |

## 4. Responsiveness, Motion & Accessibility Baseline

- **Latency budgets (Doherty Threshold / Core Web Vitals):** Acknowledge direct clicks/keypresses visually within **≤ 100 ms**; keep interactive transitions/renders within **INP ≤ 200 ms**; break long UI-thread work or offload telemetry/parsing off the main thread.
- **Purposeful motion only:** Use short functional transitions (≤ 150–200 ms) that clarify spatial/state changes. Always honor `prefers-reduced-motion` (web) / reduced-animation preferences. **Never flash or blink readable text.**
- **Universal keyboard & contrast floor:** Every interactive control must be reachable and operable via keyboard alone with logical tab order, unobstructed visible focus (`≥ 3:1`), readable contrast (`≥ 4.5:1` normal text, `≥ 3:1` large text & UI borders/icons), and comfortable hit targets (`≥ 24×24 CSS px` minimum, `≥ 44×44 px` touch). **Never convey status or chart series by color alone**—always pair color with text, icon, shape, or line style.

## 5. Mandatory Real Verification & UI Review Gate

A UI change is **never** verified from static code inspection or a single happy-path screenshot alone:
1. Run the matching platform verification protocol from `references/` (live browser/Playwright or live Qt interaction + multi-viewport / multi-DPI inspection, keyboard-only dry run, console/network/error-log audit, and real failure/disconnect/long-localized-label paths).
2. Capture before/after visual evidence and inspect actual rendered pixels for alignment, contrast, truncation, overlap, and focus visibility.
3. Measure responsiveness/CPU/frame stability whenever changing live polling, streaming charts, tables, or heavy rendering.
4. State explicitly what could not be verified when a target display, device, or hardware stand is unavailable (never substitute mocks for required hardware/stand acceptance).
5. On T2 tasks touching real UI, ensure `.quality-harness.json` declares non-empty `"manual"` UI criteria (e.g. `"manual": ["real-ui"]`) and sets `"require_results_review": true`, record factual observations in an external acceptance JSON file containing all 5 required fields per criterion (`criterion`, `version` with the 12-char snapshot ID from `verify`, `action`, `observation`, `outcome: "passed"`), and pass `--acceptance <json>` to **both** the cross-family `--stage results` review (auditing workflow logic and visual legibility) and `harness.py finish`.

## Automatic UI Review Failure Criteria

Treat any of the following as a material defect (`CONCERNS` / `BLOCK`), not cosmetic polish:
- Clipped, overlapping, or unreadable localized labels/numbers at target viewport, minimum window size, or 150–200% DPI.
- Missing error/disconnect/stale/loading/duplicate-submit states, or rendering unconfirmed commands/stale telemetry as "OK".
- Broken keyboard navigation, trapped or invisible focus, or focus obscured behind sticky overlays.
- Status or chart series encoded exclusively by red/green color without shape/icon/text differentiation.
- Uncontrolled layout shift / jittering live numbers (missing `tabular-nums`) or UI thread freezes during streaming/polling.
