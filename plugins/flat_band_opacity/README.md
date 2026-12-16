# 平带增强（flat_band_opacity）2.0

BandScope 官方外部插件（`manifest_version: 2`、`api_version: "2.0"`、`requires_app: ">=2.0.0,<3.0.0"`）。

## 功能

- 通过 `ui.slot` 贡献右侧卡片：`sidebar.right.cards`，锚定 `anchor:card.denoise` 的 `after`，`when=VisibilityPredicate(view_kinds=("3d",))`；
- 通过 `ext.volume_display_hooks` 注册能量轴不透明度倍率钩子（`flat_band_opacity.energy_opacity`）；
- 参数是逐页状态，经 `core.workspace.update_page_params(page_id, {"flat_band_opacity": ...}, recompute=False)` 写回当前页参数，并用 `core.canvas.refresh_view` 刷新已挂载视图；无效果或关闭时钩子返回全 1 倍率；
- 通过 `core.shell` 注册 `flat_band_opacity:set_state` / `flat_band_opacity:clear` 命令，并作为 `agent.tools` 工具贡献；订阅 `kernel.plugin_activated` / `kernel.plugin_reloaded` 在外壳实例变化后补注册命令。

## 数值口径

只改变显示用不透明度，不改动原始强度数组、颜色映射、色条刻度、分析结果与数据导出数值：

```
G_i(E) = exp[-4 ln(2) ((E - E_i) / w_i)^2]
m(E)   = clip(b + max_i a_i G_i(E), 0, 1 + MAX_GAIN)
```

`w_i` 为 FWHM；重叠条目取最大值而不是求和。没有任何有效条目时内部 `multiplier_for` 返回 `None`，钩子对外返回全 1 倍率。预设导入导出继续记录能量轴来源/单位但不做换算。

## 测试

- `tests/selftest.json`（入口 `numeric_selftest.py`）：高斯倍率与重叠取最大；
- `tests/ui_selftest.py`：离屏创建 3D 视图、真实点击「添加平带」/滑块、页面参数写回断言、2D/3D 指针交互、热重载状态恢复与卸载零残留。
