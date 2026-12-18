# v1.28.0 (1.x) parity harness

`v128_harness.py` + `v128_ops.py` implement the 1.x side of `SPEC.md`.
They are read-only measurements: no product file is modified, no real user
setting/registry/plugin directory is touched.

## Run

```
.venv\Scripts\python.exe scripts\validation\parity\v128_harness.py \\
    --out-dir .local\outputs\parity\v128 \\
    [--tree .local\refs\v1.28.0] [--data .local\data\WSe2_step.npz] \\
    [--only opacity_curve_drag,colormap_switch] \\
    [--max-samples 100] [--budget-sec 180]
```

Produces `report.json` (SPEC schema), `captures/*.png` (window grabs and
Win32 PrintWindow captures of the main window only) and `exports/*.png`
(publication export samples).

## How the 1.x UI is driven

- Tree import: `os.chdir(tree)` + `sys.path.insert(0, tree)`, any preloaded
  `bandscope` modules purged, and the import path asserted to be under `--tree`.
- Isolation: `_parity_common.prepare_isolation` + `setup_qt_isolation` (INI
  QSettings, redirected LOCALAPPDATA/APPDATA/TEMP/plugin/agent/project roots,
  proxy to `127.0.0.1:9`). Verified at runtime: `QSettings().fileName()` and
  `bandscope.extensions.plugin_store.extension_root()` must be under the
  isolated root (otherwise recorded in `errors`).
- Window: same order as `bandscope/app/startup.py` (qt_bootstrap high-DPI /
  plugin path, QApplication names, `APP_FEEDBACK_STYLE`, `refactored_app`
  import after QApplication, `My3DAnalyzer()`, `showMaximized` + raise).
- Input timing: every input timestamp is taken on a feeder thread via
  `_parity_common.now_ms()` and queued to the GUI thread with a Qt queued
  signal. Feedback is only accepted when a control property readback or a
  window pixel difference changes; misses stay in the denominator.

## Sample caps (single native-window run)

- `startup_first_frame`: 1 sample (fresh-process relaunch would violate the
  one-window run; measured from harness module import).
- `load_file_to_first_frame`: 3 samples (450 MB NPZ, UI-thread blocking load;
  sources are closed between samples to bound memory).
- `publication_preview_and_export`: 3 samples (full off-screen publication
  render per sample).
- Other 10 operations: target 100 samples, stopped early when
  `--budget-sec` is reached (noted in the operation notes).

## Automation-only adjustments (harness side, not product code)

- `QFileDialog` is stubbed at module level for `on_load` and the publication
  export so native file dialogs are never opened.
- `window._show_message` is temporarily silenced during load/publication to
  avoid modal message boxes blocking an unattended run (messages are noted).
- Publication export writes to `<out-dir>/exports/pub_export_NNN.png`.

## Not verified by its author

This harness was written by static reading only (per assignment no GUI, no
unittest, no network). `python -m py_compile` passes on both files; the real
run must be executed by a single foreground agent on the target machine.
