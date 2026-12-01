# Qt / PySide Desktop UI Engineering & Verification Checklist

Apply alongside `../SKILL.md` for all Qt Widgets and Qt Quick (QML) desktop applications (e.g. hardware control utilities, engineering benches, Linux desktop tools).

## 1. Layout & High-DPI Scaling (Qt 6 / PySide6 / PyQt)

- **Zero hardcoded pixel geometry:** Never position controls with `setGeometry()` or fixed magic pixel widths/heights that break on font/DPI/locale changes.
  - **Qt Widgets:** Use `QHBoxLayout`, `QVBoxLayout`, `QGridLayout`, `QFormLayout`, `QSplitter`, `QScrollArea`, and deliberate `QSizePolicy` (`Expanding`, `Preferred`, `MinimumExpanding`) with standard style spacing/margins.
  - **Qt Quick (QML):** Use `RowLayout`, `ColumnLayout`, `GridLayout`, `ApplicationWindow`, and anchors with `implicitWidth`/`implicitHeight` and `Layout.fillWidth`/`Layout.minimumWidth`.
- **High-DPI & DPR correctness:** Rely on Qt 6's default device-independent coordinate scaling (do not add deprecated `AA_EnableHighDpiScaling` shims unless targeting Qt 5). Use **SVG** or multi-DPI (`@2x`) icon assets; in custom `QPainter` / `QOpenGLWidget` code, account explicitly for `devicePixelRatio()`.
- **Long localized labels & minimum window size:** Compute minimum widths from font metrics/layouts rather than fixed pixels; enable `wordWrap` where appropriate; allow panels to scroll gracefully at the window's minimum size without clipping buttons, spinboxes, or units.

## 2. Desktop Accessibility, Keyboard & Theme Integrity

- **Built-in controls & palette inheritance:** Prefer standard Qt controls (`QPushButton`, `QDoubleSpinBox`, `QComboBox`, `QTableView`, Qt Quick Controls) and derive colors from `QPalette` / semantic theme tokens so OS light/dark and high-contrast themes work cleanly. Never hardcode dark text without setting/verifying its surface role (or vice versa).
- **Explicit keyboard ergonomics:**
  - Wire `QLabel::setBuddy()` for every form input so mnemonics and screen readers associate labels with fields.
  - Define explicit logical `QWidget::setTabOrder()` (or `activeFocusOnTab` in QML) across complex forms and grouped panels.
  - Support standard shortcuts (`Esc` closes dialogs without applying, `Enter` triggers default non-destructive action only when safe, `Ctrl+S` / `Ctrl+Z` where expected). Never bind accidental `Enter` to dangerous hardware actuation.
- **Custom widget accessibility:** For any custom `QWidget` or QML `Rectangle` acting as an interactive control, set explicit `accessibleName` / `accessibleDescription` (Widgets) or `Accessible.name` / `Accessible.role` (QML) and draw a visible focus indicator (`QStyle.State_HasFocus` / `activeFocus`).

## 3. Responsiveness & Threading Hygiene

- **Never block the Qt GUI event loop:** Run serial/USB/network I/O, hardware polling, file parsing, and heavy DSP/downsampling off the main thread (`QThread` / worker `QObject` + queued signals, or `QThreadPool`).
- **Coalesce high-rate updates:** Throttle/batch incoming telemetry repaints (e.g. 15–30 Hz UI refresh via `QTimer` reading the latest buffered sample) so 100 Hz–1 kHz device streams never starve button clicks or freeze window resizing.
- **Clean shutdown & disconnect:** Cancel timers/workers cleanly on `closeEvent`, flush/confirm safe hardware state when required, and transition controls immediately to a clear disconnected state if the port/link drops.

## 4. Verification Protocol (Offscreen Layout + Live Interaction)

1. **Automated widget/state tests:** Run Qt/pytest tests covering state transitions, input bounds, dirty vs. applied values, disconnect handling, and error preservation.
2. **Offscreen visual snapshots (layout check only):** Render screenshots across:
   - normal DPI (`1.0`) and increased DPI (`QT_SCALE_FACTOR=1.5` and `2.0`);
   - default window size and minimum window size;
   - representative states (idle, active telemetry, validation error, alarm, disconnected) with real long localized labels.
   Inspect the saved images visually for clipped text, cramped buttons, or broken alignment.
3. **Real interactive verification:** Offscreen snapshots alone do **not** verify real input/focus/polling behavior. Run real interactive scenarios (mouse + keyboard-only `Tab`/shortcuts, dialog open/close, live resize, disconnect/reconnect, and real target device/board when authorized) and record concrete observations in acceptance evidence.
