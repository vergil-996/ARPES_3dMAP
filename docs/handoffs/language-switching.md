# BandScope 三语切换验收

2026-12-30 · 本地 2.3.0 开发版本。主程序、15 个随附插件和 4 个独立官方插件已接入。保留此记录用于译文复核、人工操作和发行环境验收。未发布。

## 入口与边界

- 顶栏地球按钮和“设置 → 通用 → 语言”共用界面语言。新配置跟随系统，系统不支持时使用英语。识别到既有配置且无语言偏好时保留简体中文。切换时保留输入、选区、任务和已有内容。启动与原位刷新见[模块地图](../architecture/repository-map.md#显示语言与出图语言)。
- 工作区自动图注固定英语。出版图由单图选择、复现文件 `publication.language`、全局默认依次决定。新图初始默认英语，旧文件缺少该字段时保留已有文字，缺省自动文字用英语。自定义标题、刻意留空、数据字段、单位和数值不翻译。
- Agent 新回复优先遵循明确要求，然后取提问语言，最后取界面语言。三语任务指令指向相同操作和目标。历史正文保留原文，切换语言不能授权操作。相关代码位于 `bandscope/builtin/agent/` 的 `language.py` 与 `task_commands.py`。
- 第三方接入与自测见[插件开发指南](../../插件开发指南.md#让插件跟随界面语言)和[语言服务](../development/plugins.md#语言服务与实时刷新)。独立包最低宿主为 2.3.0，`edc_waterfall` 为 2.0.4，`flat_band_opacity`、`integral_demo`、`voxel_swarm_intro` 均为 2.0.2。

## 本机验证

按[开发与测试](../development/testing.md)隔离临时目录。分段回归最终各段退出码均为 0，共 4,478 项。表中不重复计入复测。日志位于本机 `.local/logs/lang-01a2-*`。

| 分段 | 用例数 | 退出码 |
| --- | ---: | ---: |
| architecture 严格模式 | 56 | 0 |
| core | 315 | 0 |
| kernel | 187 | 0 |
| processing | 175 | 0 |
| rendering | 233 | 0 |
| ui | 113 | 0 |
| exporting | 248 | 0 |
| plugins | 224 | 0 |
| release | 26 | 0 |
| builtin | 2,565 | 0 |
| integration | 336 | 0 |

- 本机证据目录为 `.local/outputs/lang-implementation-01a2c5f4/`。通用与插件共 20 组离线词典，每语 6,951 项，含跨模块重复项。严格模式复测核对键、具名参数、格式、换行、快捷键、富文本及 1,204 处界面调用候选。见 `catalog-counts.json`、`glossary.json` 和 `inventory.json`。静态候选项还包含日志与解析规则。
- `tests/integration/test_language_switch.py` 覆盖 EDC 草稿、双入口同步、系统与升级配置、输入和动态控件。`tests/exporting/test_publication_language.py` 覆盖图例、标题、复现文件回读、旧图及直接导出。`tests/plugins/test_official_plugin_i18n.py` 覆盖独立插件。德语窄窗调整后，更新了去噪标签缩放回归，相关 145 项通过。
- Windows Qt 隐藏窗口加载本机 WSe₂ 实测数据，取帧索引 12、E 索引 90–110 的积分图。连续切换后用户命名保留。界面截图见 `slice-light-{zh,en,de}.png`、`settings-light-{zh,en,de}.png`。德语亮暗主题另测窄窗和高缩放（设备像素比 2.1875），见 `slice-high-dark-de.png` 及 `settings-high-light-de.png`。出版图见 `figure-language/`。E 轴为索引，未当作物理能量。
- `tests/builtin/test_agent_language.py` 和 Agent 宿主测试覆盖多语控制、否定与引用、目标区分、取消和回复语言。工具审计检查 19 个插件和 110 个工具。另用本机 Ollama 模型抽测中英德回复及中文要求德语回复，共 4 例，见 `model-languages.json`。远端模型的工具执行链路仍待验证。
- 编译、2.3.0 版本核对、插件离线预检通过。插件签名验证使用测试密钥。本机未配置正式插件签名私钥。
- 两个 PyInstaller 构建均从空构建目录生成，已从可执行文件确认包含最后一次去噪修复。CPU 20 项、NVIDIA 24 项静态审计在空目录冒烟前后均通过，两次冒烟退出码均为 0，15 个随附插件均已激活。见 `dist-clean/`、`cpu-after.json` 和 `nvidia-after.json`。子进程使用不可用的本地代理，未在系统层断网。
- 在独立配置和可执行文件副本上无参启动。Windows 独立桌面探针的子进程在读取配置前退出（0xC0000142），改用当前桌面隐藏启动，按本次子进程 ID 查找窗口并正常关闭。两版首次保存 `system`，重启前分别预置德语、英语及独立的中文出版偏好，重启读取均正确。CPU 版另模拟有存储配置、无语言偏好的升级，恢复简体中文。见 `startup-BandScope/`、`startup-BandScope_NVIDIA/` 和 `legacy-BandScope/` 的截图及偏好记录。

## 待复核

1. 部分英德译文由离线机器翻译起草。模块维护者按实际场景复核低频动态提示、第三方错误、危险操作和科研术语，补验原生三维窗口及长任务中切换。不能由词典完整推断每个窗口已通过人工验收。
2. 一轮内置模块回归在工作区嵌套组用例处发生 Windows 原生异常退出（-1073741819）。该目录整段复跑和定向复测均通过，原因未定。复现时保留原生转储与同一用例前序，区分独立进程和整段执行。另有 Blender 窗口测试曾异常退出，复跑通过。
3. 正式发行前用签名安装包在干净机器复核彻底断网首启、真实旧配置升级、存储恢复、重启与 GPU 实算。按[发布流程](../development/releasing.md)执行正式校验。本轮不涉及提交、标签、上传或外部分发。
