# Industrial HMI, Hardware Control & Scientific Telemetry Checklist

Apply alongside `../SKILL.md` for all hardware-control UIs, embedded/stand control panels, diagnostic benches, and real-time measurement/telemetry dashboards (e.g., laser/optics controllers, embedded instrumentation, radar/sensor/network monitoring).

## 1. ANSI/ISA-101 High-Performance HMI Principles

- **Neutral base, color reserved for abnormal states:** Avoid "Christmas tree" screens saturated with bright green, blue, and red fills. Use calm neutral light/dark grays for normal nominal operation so **abnormal conditions and alarms pop out immediately** without operator fatigue.
- **Strict alarm hierarchy (never color alone):**
  - **Critical / Emergency (Red / Vermilion `#D55E00`):** Immediate safety or hardware-damage risk requiring operator intervention.
  - **Warning / High (Amber `#E69F00`):** Abnormal trend or degraded condition needing prompt attention.
  - **Advisory / Diagnostic (Muted accent / text badge):** Informational notice without visual noise.
  - **Mandatory double-encoding:** Every alarm and status indicator must pair color with a **distinct geometric shape/icon AND explicit text/priority label** (color-blind safe).
- **Controlled animation (flashing):** Restrict blinking strictly to **unacknowledged high-priority alarms**; stop flashing immediately once acknowledged (transition to solid state). **Never blink text**—animate only an adjacent icon, badge, or border so operators can read the fault clearly.
- **Contextual placement & progressive drill-down:** Place status/alarm badges directly beside the affected subsystem/channel (not only buried in a scrolling bottom log). Organize complex systems hierarchically: high-level system health overview → subsystem control → granular diagnostics/logs.

## 2. Hardware Control Safety & Command Lifecycle

- **Strict four-state separation:** Never collapse "user typed a number" with "hardware is at that setpoint":
  1. **Edited (unapplied draft):** Clearly marked as unsent/dirty (e.g. accent border + explicit "Apply" button).
  2. **Command sent (pending):** Control shows in-flight indicator and prevents duplicate sends until reply or timeout.
  3. **Accepted / Active vs. Independently Confirmed:** Distinguish "device ACKed setpoint" from "independent sensor readback confirms target reached" (e.g. target temperature `25.0 °C` vs. measured `24.8 °C`).
  4. **Rejected / Timed out / Interlocked:** Show exact reason, preserve the operator's typed input, and show the actual last confirmed hardware state.
- **Safe actuation & interlocks:**
  - Physically separate hazardous commands (e.g. laser/emitter `WORK`, firmware flash, profile wipe, relay switch) from routine readouts/settings.
  - Require explicit confirmation (or two-step arm/engage) proportional to physical risk; never auto-focus the hazardous confirm button.
  - Show active safety interlocks, watchdog timers, and emergency stop / safe-IDLE state prominently and unambiguously at all times.
- **Honest link & stale-data handling:** If serial/network/telemetry packets stop arriving beyond the expected heartbeat interval, immediately dim/stripe or badge readouts as **STALE (last updated N s ago) / DISCONNECTED**—never present frozen historical values as live healthy state.

## 3. Scientific Charts & High-Rate Real-Time Telemetry

- **Colorblind-safe series palette (Okabe-Ito):** Use mutually distinguishable colors paired with distinct line styles (solid/dashed/dotted) or markers:
  - Orange `#E69F00`, Sky Blue `#56B4E9`, Bluish Green `#009E73`, Blue `#0072B2`, Vermilion `#D55E00`, Reddish Purple `#CC79A7`, Yellow `#F0E442` (thick strokes/markers only, never small text on light backgrounds).
- **Honest axes, scales & units:**
  - Always display explicit SI/engineering units on axis titles and numeric readouts (keep legends separate from axis titles).
  - Never silently distort axes or clip out-of-range spikes; show nominal operating bands/limits subtly as shaded reference regions behind data traces.
  - Use `tabular-nums` for crosshair/readout panels and synchronize crosshairs across stacked time-aligned telemetry charts.
- **High-frequency rendering pipeline (100 Hz–1 kHz+):**
  - Store incoming streams in fixed-size typed **ring buffers** (avoid per-sample allocations/GC pauses).
  - Decimate to display pixel budget off the UI thread using **LTTB (Largest Triangle Three Buckets)** or **min/max envelope** so narrow transient spikes and faults are **never averaged away**.
  - Use canvas/WebGL (web) or hardware-accelerated/buffered plots (Qt `pyqtgraph`/`QCustomPlot`/OpenGL) rather than thousands of DOM/SVG nodes; verify frame time and CPU load under realistic stream rates.
