# 插件开发

- 一个插件一个目录，目录名等于 `plugin.json` 的 `id`。清单、实现、资源、使用说明与自测放在该目录内。
- 2.0 插件必须声明 `manifest_version: 2`、字符串 `api_version: "2.0"` 与 `requires_app: ">=2.0.0,<3.0.0"`；清单模型与校验见 `bandscope.contracts.plugin.PluginManifestV2` 与 `bandscope.kernel.manifest`。
- 公开协议使用 `bandscope.contracts.*`（`plugin`、`services`、`data`、`compute`、`canvas`、`persistence`、`agent`、`errors`），界面契约与槽位锚点使用 `bandscope.contracts.ui`，共享主题与复用控件使用 `bandscope.ui`。
- 不直接导入主窗口、宿主管理器、宿主渲染内部类、`bandscope.builtin.*` 或其他插件；不直接操作 VTK 或改写原始强度数据。只通过 `PluginContext` 获取服务、贡献扩展点、订阅事件与读写自身设置。
- 接口不足时，先在任务交接中提出宿主能力需求，由集成任务协调契约变更。
- 自动化测试放 `tests/plugins/<id>/`；插件目录内 `tests/selftest.json`（`selftest.numeric`）与 `tests/ui_selftest.py`（`selftest.interaction`）提供数值与离屏交互自测。
- 插件源码不进入基础安装包。使用 `python scripts/release/build_plugin.py <id>` 经内核打包链 `bandscope.kernel.packaging` 生成 `.bsplugin`；官方包使用 Ed25519 签名 sidecar，由 `bandscope.kernel.trust` 验签。
- 不随插件分发 NumPy、Qt、VTK、CUDA 等宿主依赖。检查清单版本、`api_version` 与 `requires_app` 与应用版本匹配。
- 旧 1.x 插件接口与根目录兼容导入模块已删除；1.x 插件包由 `legacy_api_unsupported` 统一拦截，不再提供兼容协议。
