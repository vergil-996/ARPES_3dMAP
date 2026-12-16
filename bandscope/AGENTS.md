# 主程序开发

遵循根目录协作约定及 [模块地图](../docs/architecture/repository-map.md)。

- 启动入口是 `start.py`：`python start.py` 转到 `bandscope.kernel.bootstrap.main`，`python start.py --agent-mcp <目标>` 转到 `bandscope.builtin.agent.mcp_bridge.main`。`bandscope/app/startup.py` 只保留 `main` / `resource_path` 薄转发。
- 公共契约在 `bandscope/contracts/`（`CONTRACTS_VERSION = "2.0-rc1"`）：`errors`、`plugin`、`services`、`data`、`compute`、`canvas`、`persistence`、`agent` 为纯数据模块，仅 `ui.py` 允许导入 PyQt5，导入无副作用。
- 微内核在 `bandscope/kernel/`，不导入 `bandscope.builtin.*` 或 `plugins.*`：`bootstrap`、`lifecycle`、`registry`、`manifest`、`compat`、`discovery`、`plugin_store`、`plugin_manager`、`packaging`、`trust`、`projects`、`trial`、`policy`、`provider_policy`、`recovery`、`selftest_runner`、`caller`。
- 产品功能以随附插件放 `bandscope/builtin/<id>/`（15 个，清单见 `bandscope/builtin/product_manifest.json`）；独立外部插件放 `plugins/<id>/`。
- 共享纯库：数据模型放 `core`，数值处理放 `processing`，渲染放 `rendering`，通用控件与主题放 `ui`，导出放 `exporting`；不导入 `builtin/*` 或 `plugins/*`，导入零副作用。
- 核心模块与插件不得导入 `plugins/<id>` 或 `bandscope.builtin/*` 的具体实现；监听、分派与跨模块协作走服务、扩展点与事件。
- 包 `__init__.py` 保持轻量，不集中导入窗口或图形库。启动顺序：`start.py` → `bandscope.kernel.bootstrap` 配置 Qt 与插件路径 → 创建 QApplication → 内核发现/激活插件 → 外壳展示窗口。
- 主窗口外壳、公共契约、生命周期、刷新时序属于共享接入点；多个任务协作时由集成任务协调修改。
- 资源路径使用 `bandscope.core.resources.resource_path`，不得依赖调用方的当前工作目录。
