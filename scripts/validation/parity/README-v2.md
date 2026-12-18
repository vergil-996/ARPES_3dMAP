# BandScope 2.0 parity harness (current working tree)

Files (owned by the v2 side):
- `v2_harness.py` — CLI, isolation, one native-window session, boot/window/startup timing, orchestration, report.json.
- `v2_ops.py` — the 13 SPEC operations plus timing/pixel/input helpers.
- shared helpers come from `_parity_common.py` (not modified).

## Run

```powershell
python scripts/validation/parity/v2_harness.py --out-dir .local/outputs/parity-v2
# optional: --tree <repo root> --data <npz> --only load_file_to_first_frame,page_switch --samples 100
```

Native window only (`QT_QPA_PLATFORM=windows`); isolation via `_parity_common.prepare_isolation` +
`setup_qt_isolation`; screenshots via `window.grab()`, `widget.grab()`, Win32 `PrintWindow(PW_RENDERFULLCONTENT)`
and `plotter.screenshot()` only (never the desktop). Reports use version `2.0-current`.

## Operation status on this working tree

Implemented through user-visible controls (target 100 valid samples each, soft per-op budget 120 s):
`startup_first_frame`, `load_file_to_first_frame`, `opacity_curve_drag`, `timeline_frame_drag`,
`levels_range_drag`, `colormap_switch`, `page_switch`, `source_switch`, `view_open_close`,
`context_menu_open`, `slice_xy_create`, `selection_and_edc`.

- `view_open_close` implements open/close via `view_cell_close` + page-tree reactivation, but **zoom/unzoom** (放大与还原)
  is not measured: the 2.0 working tree has no user-visible maximize/restore control;
  `workspace.set_view_zoomed()` is only called by the Agent runtime tool
  (`bandscope/builtin/agent/runtime.py:1414`) and recipe restore (`bandscope/builtin/persistence/service.py:371`).
- `publication_preview_and_export` is **skipped**: `PublicationExportDialog`
  (`bandscope/builtin/export/publication_dialog.py:429`) and `open_for_current_view()` (`:1092`)
  have no callers under `bandscope/`; the export toolbar button (`ui.py:143`) only pops a menu of
  direct formats that call `QFileDialog.getSaveFileName` + `builtin.export:export_page` (`ui.py:45-99`), with
  no preview. Skipped rather than faking preview timings (SPEC 7).

## 2.0 entry points used (file:line)

| role | entry point |
| --- | --- |
| window / slots | `bandscope/builtin/shell/window.py:49`, `slot_host()` `:381`, `widgets_for_item` `shell/slots.py:523` |
| floating toolbar | `bandscope/builtin/shell/floating_toolbar.py:97` (+ `window.sync_floating_toolbar()` `:331`) |
| open data | `builtin/data/widgets.py:15` (`data_open_button`, `file_picker` seam `:54`) |
| source switcher | `builtin/data/widgets.py:76` (`data_source_switcher`) |
| page tree | `builtin/workspace/page_tree.py:123,697` (`page_tree_panel` / `page_tree`) |
| view grid / close / placeholder | `builtin/workspace/view_grid.py:503,220,440` (`view_grid`, `view_cell_close`, `view_placeholder`) |
| levels / opacity / timeline cards | `builtin/display_controls/widgets.py:153,353,519` |
| colormap selector | `builtin/display_controls/colormap_selector.py:307` (`ColormapMenu` `:151`) |
| slice XY / XZ | `builtin/slicing/entry.py:79,84` (slot items `builtin.slicing:slice_xy/xz`) |
| selection tool | `builtin/crop_selection/entry.py:101` (`crop_selection_selection_button`) |
| EDC button | `builtin/spectral_analysis/entry.py:79` (slot item `builtin.spectral_analysis:edc`) |
| canvas context menu | `builtin/canvas/service.py:629,714` (`contextMenu::canvas.context_menu`, `menu.exec_` `:737`) |
| export toolbar | `builtin/export/ui.py:143` (`export_toolbar_button`) |

## Measurement notes

- Every timed input uses a worker thread (`TimedInput`) that records `_parity_common.now_ms()` before
  emitting a queued signal that runs the real QTest/QMouseEvent action on the UI thread.
- Endpoints require both a widget/service state readback and a widget pixel-signature change
  where a pixel exists; a signal or paint call alone is never accepted. Missing feedback is
  counted via `FeedbackStats.add(None)`.
- `load_file_to_first_frame` loads synchronously on the UI thread; axis recognition has no separate
  visible indicator in 2.0, so its phase ends at the kernel `data.source_loaded` event and is
  verified by `data.list_axes`/card readback afterwards. `longest_ui_freeze` is the max gap between
  5 ms QTimer heartbeat ticks.
- Drag ops: `feedback_ms` = per-move input->visible control feedback; `phases` hold medians of
  control_feedback, preview_interval (between visible preview frames) and release_to_exact_frame.
- Style ops run on a 2D XY slice page (`builtin:axis_integral`, 2D matplotlib canvas) so the image
  refresh is a genuine window-visible pixel change; opacity/timeline run on the 3D home page.
- `context_menu_open` uses a 1 ms QTimer polled from inside the nested `QMenu.exec_` event loop
  to timestamp when the visible menu appears, then closes it.

## Known defect recorded (not fixed)

`record_view_defect()` captures the active view-cell pixel statistics, visible
`view_placeholder`/`view_placeholder_text` widgets and VTK plotter screenshot stats; the result is written
to `report.errors` as a `VIEW_CHECK[...]` line (and summarized in operation notes), so the 3D
empty-state-hint placeholder issue is reported honestly rather than hidden.

## Isolation / environment risks

- `source_switch` loads the same WSe2 npz twice (two in-memory sources) as required by SPEC; memory
  peak is therefore roughly double the dataset size.
- Zoom/unzoom and publication preview/export cannot be measured from the UI in this tree (see above).
- The harness was written statically (no GUI run in its authoring session); all Qt widget event paths
  above are documented from the product source and must be validated on the first real run.
