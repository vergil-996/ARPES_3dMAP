# 第 2 阶段刷新契约（集成任务定义）

> 归属：1.x 业务功能恢复任务（`full-pluginization-parity.md` 阶段 2）。
> 目的：在不改变任何现有公开行为的前提下，把「连续拖动预览 / 松手精确提交」、合并、过期丢弃与重复渲染去重接入 2.0 画布与显示控件。
> 对应差异条目：G3-006、G3-014、G3-016、G3-017、G3-019、G3-021、G3-022、G3-024、G3-029、G3-030、G3-031、G3-032（详见 `full-pluginization-parity-findings.md` 3.1）。

## 0. 现状（已核实）

- `bandscope/rendering/refresh_pipeline.py:109` 已有 `RefreshCoordinator`：预览/精确两档请求、按代数判过期、按视图/源作废、预览间隔 66 ms、精确空闲 180 ms、单线程计算池；**当前零调用方**。
- 画布服务已有 `refresh_view(view_id)`（`builtin/canvas/service.py:1607`）与 `refresh_volume_display()`（`:1316`），显示控件通过 `CORE_WORKSPACE` / `CORE_CANVAS` 服务写页面参数并触发刷新。
- 同一次 3D 更新目前会提交 2 次体积渲染 + ≥3 次 `plotter.render()`（G3-017/G3-032）；显示类刷新仍会重新 `capture_view_data`（G3-030）。

## 1. 画布服务新增接口（additive）

在 `bandscope/contracts/canvas.py` 的 `ICanvasService` 与 `bandscope/builtin/canvas/service.py` 的实现上**新增**（不改动任何既有方法签名）：

```python
def request_refresh(
    self,
    view_id: str,
    *,
    cause: str,                  # 如 "opacity_drag" / "levels_drag" / "timeline_drag" / "camera_commit"
    quality: str = "exact",      # "preview" | "exact"
    page_id: Optional[str] = None,
    source_id: Optional[str] = None,
    display_only: bool = False,  # True 时不得重新 capture_view_data、不得重算数据
) -> None: ...
```

语义（两方都必须严格实现）：

1. `quality="preview"`：合并同一视图的连续请求（只保留最新），按协调器预览间隔派发；只走低开销路径——复用最近一次 `DataSnapshot` 与 `display_fields`，只重算显示映射。
2. `quality="exact"`：作废该视图待处理的预览，按最终参数精确刷新一次；精确刷新在途时到达的新请求不得被旧结果覆盖。
3. `display_only=True`：禁止调用 `data.capture_view_data`，也禁止重算数据（只重算显示映射 / 色阶 / 不透明度）。
4. **过期门控**：结果返回时若视图已关闭、页面或数据源已切换、或已有更新的代数，则丢弃——不绘制、不报错、不回写卡片、不弹旧错误提示。
5. 现有 `refresh_view(view_id)` 行为保持不变（等价于 `request_refresh(view_id, cause="legacy", quality="exact")`）。

## 2. 显示控件侧约定

- 连续拖动（不透明度曲线、色阶 / 色带、帧与时间轴、区间条、旋转盘）只发 `quality="preview"`（纯显示类改动同时带 `display_only=True`）；**控件自身位置必须立即跟随输入**，不得等待画布。
- 松手、编辑完成、切页、导出前发一次 `quality="exact"`。
- 程序回填（`setValue` 等）不得触发新的刷新循环：控件必须能区分「用户输入」与「程序回填」。
- 页面参数仍走现有 workspace 通路写入；不得新增绕过页面的写入口。

## 3. 不变量（两方都必须满足，并各自补测试）

- 同一次逻辑更新最多提交**一次**体积渲染与**一次** `plotter.render()`（G3-017、G3-032）。
- 不透明度倍率未变化时不得重新渲染（G3-032）。
- 过期结果不得覆盖新画面，也不得把旧错误提示落到新页（G3-029、验收流程 4）。
- 直方图等统计量按「页 + 数据/显示签名」缓存，数据或冻结范围变化才重算，且不得在 UI 线程做全量重算（G3-014）。
- 时间轴 / 区间条只保留**一条**写回通路，`time_interval` 只用一种 schema（G3-021）。

## 4. 验证要求

- 不得放宽任何现有断言；新增测试必须覆盖：多次拖动 → 受控次数的渲染（合并）、松手精确一次、过期丢弃、`display_only` 不重取数据、同一次更新只提交一次 3D 渲染。
- 自动化测试只用离屏 + 合成数据；**不要**在子任务里启动原生窗口（本机前台被占用，原生窗口抓图与时延不可信）。
- 可见时延的实测由集成任务在独占前台时统一执行，子任务只需提供可计数的插桩（渲染次数、取数次数、丢弃次数）。

## 5. 边界

- `bandscope/contracts/` 属集成任务共享文件：本契约只允许**新增**方法，不得修改或删除既有声明；如需更多契约变更，先向集成任务说明再动手。
- 工作区已有未提交的 1.x 外观恢复改动（`canvas/surfaces.py`、`display_controls/*`、`shell/*` 等）：只做定点修改，不得回退或覆盖。