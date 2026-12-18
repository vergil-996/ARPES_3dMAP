# 对照测量契约（v1.28.0 ↔ 2.0 当前工作区）

本目录下的两个脚本必须产出**同一套操作 ID、同一套指标名、同一套 JSON 结构**，
以便在同一台机器、同一数据、同一窗口条件下逐项比较。脚本本身只负责测量与留证，
不修改任何产品源码，不写用户真实设置。

## 共同约束

1. **隔离**：必须把 `QSettings`（IniFormat + 指定目录）、`LOCALAPPDATA`、`APPDATA`、`TEMP`/`TMP`、
   插件/扩展根、Agent 根、工程根全部指向 `--out-dir` 下的临时目录；`HTTP_PROXY`/`HTTPS_PROXY`
   指向 `http://127.0.0.1:9`（禁止联网）。**绝不**写用户真实注册表、真实设置或真实插件目录。
2. **数据**：默认 `.local/data/WSe2_step.npz`（150×150×200×25）。允许 `--data` 覆盖。
3. **窗口**：原生窗口（`QT_QPA_PLATFORM=windows`），最大化；记录窗口尺寸、`devicePixelRatio`、
   屏幕几何、主题名、Qt 平台名。两版必须使用同一套取值并写入报告。
4. **截图**：用 `window.grab()` 或 Win32 `PrintWindow` 抓窗口本身，**不要**用整屏抓取
   （会被用户其他窗口遮挡）。每张图记录 `id` / `path` / `kind`（`window` | `widget` | `plotter`）。
5. **计时口径**：
   - 输入时刻在界面线程外记录；终点必须是**屏幕上可见变化**（控件状态变化经控件属性读回确认，
     或截图像素差分），**只有信号或绘图调用不算证据**。
   - 连续拖动：允许合并中间画面，按「单向拖动首次到达或越过目标位置」的画面计时；
     另记录连续预览帧间隔。
   - 每个操作尽量取 ≥100 个有效输入样本；不足时在 `notes` 写明原因。
   - 漏反馈（无可见变化）计入失败样本，不得从分母中剔除。
6. **只读**：不得修改 `bandscope/`、`plugins/`、`tests/`、`docs/`、`packaging/` 与仓库根；
   不得执行 `git stash/checkout/reset/clean/commit/add`。
7. **不得伪造**：无法实现或无法测准的操作写 `{"id": ..., "skipped": true, "reason": "..."}`，
   不得静默丢弃，也不得用静态截图冒充时延结论。

## 固定操作 ID（两版都必须实现或显式标记跳过）

| id | 含义 | 必须记录的分段 |
| --- | --- | --- |
| `startup_first_frame` | 进程启动到主窗口首帧可操作 | `launch_to_window_visible`、`window_to_first_paint` |
| `load_file_to_first_frame` | 选定文件到首帧可操作 | `select_to_first_feedback`、`feedback_to_data_card`、`axis_recognition`、`auto_page_created`、`first_frame_rendered`、`longest_ui_freeze` |
| `opacity_curve_drag` | 不透明度曲线控制点连续拖动 + 松手 | `control_feedback`、`preview_interval`、`release_to_exact_frame` |
| `timeline_frame_drag` | 时间轴/帧切换连续拖动 + 松手 | 同上 |
| `levels_range_drag` | 色阶范围连续拖动 + 松手 | 同上 |
| `colormap_switch` | 切换色带 | `control_feedback`、`image_refresh` |
| `page_switch` | 页面树切换页面 | `control_feedback`、`first_frame` |
| `source_switch` | 切换数据源（需先加载第二个源） | `control_feedback`、`first_frame` |
| `view_open_close` | 打开/关闭视图、放大与还原 | `control_feedback`、`first_frame` |
| `context_menu_open` | 右键菜单弹出 | `input_to_menu_visible` |
| `slice_xy_create` | 从 3D 主页新建 XY 切片 | `command_to_first_frame` |
| `selection_and_edc` | 框选后生成 EDC | `command_to_first_frame` |
| `publication_preview_and_export` | 出版图预览 + 写出 + 回读 | `preview_refresh`、`write`、`readback` |

## 报告结构（`report.json`）

```json
{
  "version": "v1.28.0 | 2.0-current",
  "commit": "<git sha 或工作区说明>",
  "started_at": "ISO8601",
  "finished_at": "ISO8601",
  "environment": {
    "qt_platform": "windows",
    "window": {"width": 0, "height": 0},
    "device_pixel_ratio": 0.0,
    "screen": {"width": 0, "height": 0},
    "theme": "",
    "python": "",
    "vtk": "",
    "data_path": "",
    "data_shape": []
  },
  "operations": [
    {
      "id": "opacity_curve_drag",
      "title": "",
      "samples": 100,
      "feedback_ms": {"p50": 0.0, "p95": 0.0, "max": 0.0, "within_50ms_ratio": 0.0, "missing_feedback": 0},
      "phases": [{"name": "control_feedback", "ms": 0.0}, {"name": "preview_interval", "ms": 0.0}, {"name": "release_to_exact_frame", "ms": 0.0}],
      "notes": "",
      "skipped": false
    }
  ],
  "screenshots": [{"id": "", "path": "", "kind": "window"}],
  "errors": []
}
```

指标定义：
- `feedback_ms`：**输入到可见反馈**的耗时分布（`p50` / `p95` / `max` 为毫秒；
  `within_50ms_ratio` 为 50 ms 内产生可见反馈的样本比例；`missing_feedback` 为无可见反馈的样本数）。
- `phases`：该操作各阶段的单独耗时（毫秒），阶段名取上表。
- 所有数字必须是实测值；无法测得时填 `null` 并在 `notes` 说明。

## 文件归属

- `v128_harness.py` + `v128_ops.py`：v1.28.0（1.x）侧。
- `v2_harness.py` + `v2_ops.py`：2.0 当前工作区侧。
- `_parity_common.py`：两版共用的隔离、计时、截图与报告工具（由先到者创建，后到者复用，不得重复实现）。
