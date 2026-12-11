# MatElab 承载官方插件包，更新源同时决定官方插件目录来源

- 日期：2026-12-10
- 状态：源码与自动化测试已实施并通过回归；真实 MatElab 上传（随 v1.26.1 正式记录）、记录「插件」模块与首次经客户端完整下载插件包并验签均已执行并通过（2026-12-11）。给 v1.26.0 记录补挂不再需要：v1.26.1 记录已带「插件」模块，客户端按「含官方目录的最高版本记录」取到它。真实窗口与冻结包验收未执行。
- 负责范围：`bandscope/updates/matelab_source.py`、`bandscope/updates/update_controller.py`、`bandscope/updates/update_settings_dialog.py`、`bandscope/extensions/catalog.py`、`bandscope/extensions/plugin_dialog.py`、`bandscope/app/refactored_app.py`（设置窗口接线）、`scripts/release/publish_matelab.py`、`scripts/release/publish_matelab_driver.py`、`scripts/validation/verify_matelab_release.py` 及对应测试。
- 共享文件：`AGENTS.md`、`README.md`、`docs/development/releasing.md`、`docs/plans/README.md`、`bandscope/app_metadata.py`。

## 目标

让 MatElab 更新源也能存放官方插件包与插件目录，并使「更新设置」里的更新源同时作用于安装包与官方插件来源目录：源选 MatElab 时，目录与插件包都从 MatElab 取。

## 设计要点

1. **目录字节与 GitHub 同一份**：MatElab 记录里放同一个 `plugins-index.json` 与 `.sig`，条目 URL 仍指向 GitHub；MatElab 侧按文件名解析目录、包与签名，传输一律走 MatElab，内容仍按目录声明的大小／摘要校验并做 Ed25519 验签。不生成第二份目录、不重签。
2. **严格按源，不回退**：源为 MatElab 时取不到目录或包（未登录、记录里没有插件模块、网络失败）就显示原因并指向「设置 → 应用管理 → 更新设置」，不改用 GitHub；本机缓存目录仍可浏览，下载走当前源。
3. **记录结构**：每条版本记录新增「插件」files 模块，放 `plugins-index.json`、`.sig` 以及目录引用的全部 `.bsplugin` 与 `.bsplugin.sig`。老客户端只认安装包文件名，不受影响。
4. **目录记录发现**：`MatelabReleaseClient.fetch_catalog_release()` 取含目录的最高版本记录；没有「插件」模块的旧记录被跳过。
5. **并发**：每个消费者（更新控制器、插件面板）各持一个 MatElab 客户端实例，实例内用 `threading.RLock` 保护会话、令牌与两张文件引用表（安装包与插件分表）。

## 实施内容

- `matelab_source.py`：插件文件识别、`_parse_record` / `_release_from_refs`、`fetch_catalog_release()`、`open_asset(name, expected_size, expected_sha256)`（记录摘要／大小与目录声明不一致或记录缺摘要时拒绝）、`RLock`、`source_label`。
- `catalog.py`：`CatalogSource` 协议、`_release_for_catalog()`、`_open_asset()`、源资产强制非空摘要、`source_label`；GitHub 路径行为不变。
- `update_controller.py`：`create_catalog_client()`、`_reset_source_state()` 重建目录客户端、`source_changed` 信号（仅在源实际改变时发出）。
- `plugin_dialog.py`：`catalog_client_provider`、`on_source_changed()`（摘掉在途线程、丢弃旧源结果、回到缓存并按需重取）、状态行来源标注与未登录提示。
- `refactored_app.py`：面板接 provider 并连接 `source_changed`。
- `update_settings_dialog.py`：源提示与登录提示改为「更新源同时决定安装包与官方插件目录的来源」。
- `publish_matelab.py`：`--catalog`、`--plugin-dir`、`--plugins-only`、`--attach-plugins`、`--uid`、`--dry-run`；上传前校验目录与各包签名、核对目录声明的宿主版本；上传后比对服务器回传摘要；记录新增「插件」模块；目录与其签名取 `--catalog` 指定位置，可与 `--plugin-dir` 不同目录。
- `publish_matelab_driver.py`：新增 `plugins` 步骤，`record` 步骤带上插件模块。
- `verify_matelab_release.py`：安装包期望值改惰性计算；新增 `plugins`（只读核对）与 `download-plugin`（完整下载并验签）步骤，支持 `--notebook`、`--artifacts`、`--plugin-id`、`--expect`。

## 验收结果

- 自动化（2026-12-10）：`tests.updates.test_matelab_source` 26 项、`tests.updates.test_update_sources` 25 项、`tests.updates.test_update_settings_dialog` 16 项、`tests.extensions.test_catalog` 33 项、`tests.extensions.test_catalog_dialog` 18 项、`tests.release.test_publish_matelab` 12 项，合并 130 项通过；全量回归结果见本记录末尾「全量回归」。
- 发布脚本本地校验：`--dry-run` 用本机重打包并签名的 `voxel_swarm_intro` 1.6.0 目录跑通（不联网、不上传）。包与签名在 `.local/outputs/matelab-plugin-test/`（`BandScope-voxel_swarm_intro-1.6.0.bsplugin`，sha256 `7c861293…`）；正式记录本口径的测试目录在 `.local/outputs/matelab-plugin-test-official/plugins-index.json`（声明宿主 `1.26.0-test.1`，sha256 `89c21e76…`，修订号 1，仅 1 条记录）及各自 `.sig`。本机签名私钥与内置公钥 `bandscope-official-2026` 匹配。
- 2026-12-10 补修：`--catalog` 与 `--plugin-dir` 不在同一目录时，目录与其签名改为取 `--catalog` 指定的位置（原先会从插件目录取同名文件）；`tests/release/test_publish_matelab.py` 增至 13 项并通过。
- 2026-12-11 真实发布（v1.26.1）：`publish_matelab_driver.py` 的 `plugins` 步骤上传 22 个文件（`plugins-index.json` 与 `.sig`、目录引用的 10 个 `.bsplugin` 与 10 个 `.sig`；历史版本包按目录里的 URL 从对应 GitHub Release 取回并核对 `sha256`），服务器回传摘要逐项一致；`record` 步骤创建 `bandscope-release-1.26.1`，记录含「manifest」「安装包」「插件」三个模块。`verify_matelab_release.py plugins` 22/22 PASS；`download-plugin --plugin-id voxel_swarm_intro` 完整下载 1.6.0 并验签 `verified=True`（sha256 `5f1ce757…`）；`check` 从 1.26.0 对 CPU／NVIDIA 均发现 1.26.1。

## 全量回归

2026-12-10 按目录分段运行（`python -m unittest discover -s tests\<目录> -t . -v`，日志在 `.local/logs/full-<目录>.log`），全部通过：

| 目录 | 项数 |
| --- | --- |
| core | 236 |
| exporting | 392 |
| extensions | 517 |
| integration | 914 |
| plugins | 185 |
| processing | 133 |
| release | 12 |
| rendering | 202 |
| ui | 649 |
| updates | 86 |
| 合计 | 3326 |

2026-12-11 v1.26.1 发布前按 CI 依赖（`.local/ci-venv`）复跑：**3372 项通过**（5 项跳过，日志 `.local/logs/ci-deps-full-1.26.1-utf8.log`），含裁剪／框选解耦新增用例；详见 [v1.26.1 发布说明](../archive/releases/v1.26.1.md)。

## 未执行与待办

- 真实窗口验收（切源后官方插件页重取、MatElab 源下安装与重启生效）：未执行。
- 冻结包与安装器验收：未执行。
- 已完成（2026-12-11，随 v1.26.1）：正式记录「BandScope v1.26.1」（uid `bandscope-release-1.26.1`）的「插件」模块上传 22 个文件（目录 + `.sig`、10 个 `.bsplugin` + 10 个 `.sig`），服务器回传摘要与目录声明一致；只读 `plugins` 核对 22/22 PASS；首次经客户端完整下载 `voxel_swarm_intro` 1.6.0 并验签通过。`eln_api/export` 的文件字段形状与推断一致（`plugins` 核对能逐项取到 size／sha256）。首轮 `eln_api/export` 被服务器断开一次，重试通过。
- 不再需要：给 v1.26.0 记录补挂「插件」模块；`--attach-plugins` 对既有记录追加模块仍未实测（本次是新建记录时直接带插件模块）。

## 下一步

1. 真实窗口验收：切换更新源后插件页从 MatElab 重取目录，并在 MatElab 源下安装插件、重启生效；冻结包与安装器验收。
2. 全部关闭后连同材料归档到 `docs/archive/`，并从计划索引移出。
