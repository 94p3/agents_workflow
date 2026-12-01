# Web UI Engineering & Verification Checklist

Apply alongside `../SKILL.md` for all browser-rendered web applications, dashboards, and interactive views.

## 1. Accessibility — WCAG 2.2 AA & WAI-ARIA APG

- **Semantic HTML first:** Prefer native `<button>`, `<a href>`, `<input>`, `<select>`, `<label for>`, `<fieldset>/<legend>`, `<dialog>`, `<main>/<nav>/<header>` over clickable `<div>`/`<span>`. Add ARIA only when native semantics cannot express the widget.
- **Logical focus order (`SC 2.4.3`):** DOM order matches visual reading order. Never use positive `tabindex` (`tabindex="1"`+); use only `0` (natural tab stop) or `-1` (programmatic focus).
- **Visible, unobstructed focus (`SC 2.4.7`, `SC 2.4.11`):** Never strip focus outlines (`outline: none`) without a high-contrast `:focus-visible` indicator (`≥ 3:1` against adjacent colors, ≥ 2px clear ring). Add `scroll-margin` / `scroll-padding` so sticky headers, footers, or floating toolbars **never** obscure a focused element.
- **No keyboard traps (`SC 2.1.2`) & APG parity:** Modals/drawers trap focus internally *while open*, close on `Escape`, and restore focus to their trigger on close. Custom tabs, menus, comboboxes, and accordions must match WAI-ARIA APG key bindings (`Arrow` keys, `Home`/`End`, `Enter`/`Space`, `Escape`) and programmatic attributes (`aria-expanded`, `aria-selected`, `aria-controls`, `aria-describedby`, `aria-live="polite"`/`"assertive"` for async status).
- **Target size (`SC 2.5.8`):** Interactive targets must be at least **24×24 CSS px** (target **44×44 px** on touch/mobile or dense operator panels), using transparent padding or hit-area pseudo-elements around small icons.
- **Contrast (`SC 1.4.3`, `SC 1.4.11`):** Normal text `≥ 4.5:1`; large text (≥ 24 px or bold ≥ 18.66 px) `≥ 3:1`; interactive borders, focus rings, checkboxes, and meaningful icons `≥ 3:1`. Support both light and dark themes cleanly if the project uses them.

## 2. Performance, Layout Stability & CSS Craft

- **Core Web Vitals targets:** `INP ≤ 200 ms`, `CLS = 0` (reserve explicit dimensions/aspect ratios for async cards, charts, banners, and images so content never jumps).
- **Numeric & text stability:** Apply `font-variant-numeric: tabular-nums` to live metrics, counters, timestamps, and numeric table columns. Use `min-width: 0` inside flex/grid items and `overflow-wrap: anywhere` / deliberate ellipsis + tooltip so long localized strings or paths never blow out grid tracks.
- **Main-thread hygiene:** Break long tasks (> 50 ms), debounce/cancel stale fetch/polling requests (`AbortController`), virtualize large tables/logs (> ~200 rows), and offload heavy data transformation to Web Workers.
- **Reduced motion:** Wrap non-essential transitions and animations in `@media (prefers-reduced-motion: reduce)` so vestibular-sensitive users get instant state changes.

## 3. Real Browser Verification Protocol (Playwright / Browser Subagent)

Before declaring web UI work complete:
1. **End-to-end primary & failure flows:** Drive the real rendered app through happy path, invalid input, API error/timeout, slow response / double-click, empty state, and disconnect/reconnect.
2. **Console & network audit:** Confirm zero uncaught page errors, zero unexpected console errors, and no unintended 4xx/5xx or polling storms in network requests.
3. **Keyboard-only dry run:** Complete core journeys strictly with `Tab`, `Shift+Tab`, `Enter`, `Space`, `Arrow`, and `Escape`; verify focus is always visible, never trapped, and never hidden behind sticky bars.
4. **Automated accessibility sweep:** Run `axe-core` (when available) as a mechanical baseline—remembering automated tools catch ~30–50% of defects and never replace manual keyboard/visual inspection.
5. **Multi-viewport visual inspection:** Capture and actually inspect rendered screenshots across representative desktop and narrow/tablet viewports (e.g. `1440×900`, `1280×720`, and narrow/mobile if supported), checking alignment, contrast, wrapping of long localized labels, and light/dark themes.
