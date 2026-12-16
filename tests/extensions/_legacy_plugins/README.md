# 旧 1.x 宿主测试的插件源码夹具

`flat_band_opacity/`、`integral_demo/`、`edc_waterfall/`、`voxel_swarm_intro/` 是 Wave 4 之前的
**1.x 版**源码（从提交 `57aa98e` 逐字节抽出）。

- 仓库里的 `plugins/<id>/` 已在 Wave 4 重写为 2.0 协议，旧 1.x 宿主（`bandscope/extensions/*`）
  无法再从它们构建 1.x 包。
- 仍在验证旧宿主的测试改从本目录取源（经 `tests/support/legacy_plugins.py`）：
  `tests/extensions/test_plugin_session.py`、`test_plugin_manager.py::RealPackageTests`、
  `tests/integration/test_plugin_sandbox_flow.py`、`test_plugin_analysis_flow.py`、
  `test_plugin_derived_flow.py`、`test_volume_intro_flow.py`、`test_volume_transition_flow.py`。
- Wave 5 清退旧 API 时，本目录与 `tests/extensions/**`、`bandscope/extensions/**` 一并删除。
