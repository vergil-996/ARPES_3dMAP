# 体素蜂群入场（voxel_swarm_intro）2.0

BandScope 官方外部插件（`manifest_version: 2`、`api_version: "2.0"`、`requires_app: ">=2.0.0,<3.0.0"`）。

## 行为

- 订阅 `canvas.volume_loaded` / `canvas.volume_transition` / `canvas.volume_migration` 事件；
- 经 `core.canvas.acquire_overlay_layer(view_id, layer_id, z_order=80)` 获取 3D 声明式叠加层（**不传 `owner_plugin_id`**，归属由调用方上下文决定），提交 `ParticleCloud3D` 粒子帧与逐体素 `alpha` 揭示通道：
  - `positions`：当前帧粒子世界坐标 `(N,3)`；`landing`：目标体素位置 `(N,3)`（退场 / 流出为 `None`）；
  - `scalars`：0~1 显示位置；`alpha`：逐粒子不透明度（入场 / 吸回 / 涌入按落位进度淡出，退场 / 流出按既有公式淡出）；
- 事件载荷约定（示例）：

```python
{
    "view_id": "view-1", "source_token": "intro-1", "kind": "intro",
    "targets": [[x, y, z], ...], "weights": [0.1, ...],
    "shape": [64, 64, 64], "spacing": [1.0, 1.0, 1.0], "origin": [0.0, 0.0, 0.0],
    # 迁移事件另可带 flow_direction / flow_distance / flow_phase
}
```

  缺少目标体素或形状不匹配时记录 warning 并忽略该事件，不抛异常；
- 参数是插件级设置（总开关、时长、粒子数、磁力、旋进、散开范围、尺寸、退场开关与时长），经 `ext.settings_pages` 贡献设置页并写入 `ctx.settings_store()`；
- 注册 `voxel_swarm_intro:set_params` / `voxel_swarm_intro:clear_overlays` 命令与 `agent.tools` 工具，并在内核激活/重载事件时补注册命令；停用 / 热重载时停止时钟、清空并释放全部叠加层句柄；
- 只读输入，绝不修改原始强度、颜色映射、色条或导出数值。

## 测试

- `tests/selftest.json`（入口 `numeric_selftest.py`）：固定种子下的落位位置、标量与落位进度；
- `tests/ui_selftest.py`：两视图 + 单视图入场、裁剪退场与吸回、多视图成对迁移、设置页滑块与重置按钮、2D/3D 指针交互、热重载参数恢复与事件重订阅、卸载零残留且无幽灵叠加层。
