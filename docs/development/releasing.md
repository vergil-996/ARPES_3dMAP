# 构建与发布

在仓库根目录运行命令。私有维护记录与签名材料留在 `.local/maintainer/` 或外部安全位置，不纳入 Git。

## 发布前检查

自 2026-12-25 起，按宿主版本和改动风险确定本机回归范围，取代 2026-12-18 所有版本均须本机全量回归的约定。以相对上一发布版的全部改动为准。

| 宿主版本变更 | 本机回归范围 |
| --- | --- |
| 提升主版本号或次版本号 | 按目录分段跑完全量回归 |
| 仅提升修订号，改动局部、影响范围明确且风险低 | 默认只跑受影响模块测试和相关集成测试 |
| 仅提升修订号，但风险高或影响范围不明 | 按目录分段跑完全量回归 |

高风险改动包括内核架构、公共契约、插件加载机制、工作区关键生命周期或全局状态管理、底层数据结构、公共数据加载与计算逻辑、Qt 对象生命周期、多线程、VTK 渲染链路、原生崩溃修复、公共依赖、构建配置及运行环境的变化。仅同步版本号等发布元数据不触发高风险判定。涉及图形渲染的修复仍须做针对性的真实窗口验收，见[开发与测试](testing.md)。

**所有版本均须通过发布链路预检和严格模式架构守护。** 全量回归已覆盖的受影响模块测试和相关集成测试无需单独重跑。所有适用的本机检查通过后才能提交并推送标签。所有版本的标签 CI 均须通过完整回归和发布检查。

### 所有版本的本机检查

Windows 上用项目解释器 `.\.venv\Scripts\python.exe`。运行前在 `.local/outputs/` 下新建独立临时目录，将当前进程的 `TMPDIR`、`TEMP` 和 `TMP` 指向它并核对 `tempfile.gettempdir()`，结束后仅清理本次临时目录，完整日志写入 `.local/logs/`。将示例标签 `v2.0.0` 换成待发布标签。

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
python scripts/release/check_release_version.py v2.0.0
python -m compileall -q bandscope plugins scripts tests start.py
python -m unittest tests.kernel.test_packaging_trust tests.kernel.test_plugin_manager tests.kernel.test_plugin_store tests.kernel.test_projects_trial tests.kernel.test_selftest_runner -v
python -m unittest tests.builtin.test_updates_catalog tests.builtin.test_updates_official_download tests.builtin.test_updates_service tests.release.test_publish_matelab -v
python scripts/release/sign_plugin.py --check-only
python scripts/validation/verify_v2_plugin_release.py
$env:BANDSCOPE_INVARIANTS_STRICT = '1'
python -m unittest tests.architecture.test_pluginization_invariants
if ($LASTEXITCODE -ne 0) { throw "architecture invariants failed" }
```

### 按版本执行本机回归

低风险修订版按[开发与测试](testing.md)运行受影响模块测试和相关集成测试，覆盖修复场景及其关联行为。主版本、次版本和高风险修订版继续执行下列命令，每个目录的退出码均须为 0。

```powershell
Get-ChildItem tests -Directory | Where-Object { $_.Name -ne '__pycache__' -and $_.Name -ne 'support' } | ForEach-Object {
  python -m unittest discover -s "tests/$($_.Name)" -t .
  if ($LASTEXITCODE -ne 0) { throw "regression failed in tests/$($_.Name)" }
}
```

### 预检与版本核对说明

新版预检在临时目录用测试密钥打包并验签全部四个官方插件，检查跨版本目录、MatElab 文件集、客户端模拟下载、插件双自测、生命周期与核心服务回退。预检不联网，不写正式产物。正式签名密钥核对见下文「插件签名密钥」第 4 步。`scripts/validation/verify_plugin_release_flow.py` 依赖已删除的 1.x 扩展模块，属于 1.x 历史遗留、已失效（未删除，清单见 [Wave 5 失效脚本清单](../handoffs/wave5-legacy-scripts.md)），不再作为发布前检查。

版本引用点（改版本号时逐一核对）：`bandscope/app_metadata.py` 的 `APP_VERSION` 是主版本号，标签校验与构建脚本都以它为准；`bandscope/kernel/compat.py` 的 `KERNEL_APP_VERSION` 是插件清单与打包默认核对的主程序版本；`bandscope/builtin/product_manifest.json` 的 `target_app_version` 与 `contracts_version` 声明 2.0 目标版本与契约版本；`packaging/windows/BandScope.iss` 的默认 `AppVersion` 同步到当前版本。`bandscope/contracts/__init__.py` 的 `CONTRACTS_VERSION`（当前 `2.0-rc1`）只在契约发版时变更。`.github/workflows/release.yml` 动态读取 `APP_VERSION` 校验标签并传给安装器，不写死版本。人工视觉验收见 [测试指南](testing.md)，不要将自动化通过等同于全部界面验收完成。

同步更新英文首页 `README.md` 的 `Source version **vX.Y.Z**` 和中文首页 `README.zh-CN.md` 的 `当前源码版本为 **vX.Y.Z**`。正式发版时去掉两个首页的开发中提示。首页的发布说明入口指向 [GitHub Releases](https://github.com/vergil-996/ARPES_3dMAP/releases)，不逐版列出变更。

在[发布说明目录](../archive/releases/)按版本维护详细变更。开发中的草稿命名为 `vX.Y.Z.draft.md`。推送标签前核对内容，移除草稿标记并定稿为 `vX.Y.Z.md`。标签 CI 用标签名查找同名 Markdown 文件，通过 `gh release create --notes-file` 将正文加入 GitHub Release。

**本机全绿不能替代 CI，标签 CI 仍会再跑一遍完整回归**：CI 按 `requirements.txt` 解析最新版依赖，本机可能落后（历史上 v1.23.0 的依赖版本断言、v1.24.0 的像素容差、v1.27.0 首次标签的 `test_stdio` 都是本机全绿而在标签上失败）；CI runner 没有可用 OpenGL，真实 VTK 渲染与迟到的 Qt 回调会以访问违例带走整个测试进程（v2.0.0 首发即如此，只能靠 `requires_opengl` 守卫与 `sip.isdeleted` 守卫）；本机高 DPI 也会让按屏幕像素取样的断言与 CI 的 100% 结果不同。本机全量回归的作用是把本机就能发现的问题挡在推标签之前，避免「推标签 → CI 失败 → 移标签重跑」的往返。测试作业失败时不会创建 Release，按下文「CI 与正式发布」移动标签重跑即可。

插件目录的内容冲突（同一 id/version 换了内容）只能在 CI 发现：本机重打包的摘要与线上目录不同（见下文「本机与线上的摘要口径」），在本机做 `--merge` 比对会把未改动的插件误判成内容被替换。插件源码改了就提升插件版本。

开发阶段的本机全量回归不能替代 CI：本机 `.venv` 的依赖版本可能落后于 CI：CI 每次按 `requirements.txt` 解析最新版（2026-11-26 实测 matplotlib 3.11.2、scipy 1.18.1、numpy 2.5.5、vtk 9.7.2、PyQt5 5.15.11；2026-12-23 实测 PyQt5 5.15.12 在 CI 中导致多个目录的 Qt 用例访问违例，已在 `requirements.txt` 限制 `<5.15.12`，待验证后再放开），而本机可能仍是旧版本。依赖内部实现变化足以让“本机全绿”的断言在 CI 失败（v1.23.0 首次 tag 就因此失败过：matplotlib 3.11 改用画布级 `_load_blit_background`、scipy 1.18 的 Savitzky-Golay 两条路径差 1 ULP）；此外本机高 DPI 缩放会让按屏幕像素取样的断言与 CI 的 100% 结果不一致。像素取样统一走 `tests/support/pixels.py` 的 1:1 逻辑像素渲染，浮点比较用 `assert_allclose`，不要写死跨版本会变的属性名或绝对色值。鼠标点击类断言不要写死数据坐标容差：整数像素量化本身就有半像素误差，新增控件行或字体度量变化都会移动 axes；按当前布局把半像素换算成逻辑坐标（现行对话框交互测试见 `tests/builtin/test_calibration_plugin.py`，旧 `tests/ui/test_momentum_calibration_dialog.py` 已随 Wave 5 删除，不再作为入口），否则 matplotlib 小版本升级后会出现假失败（v1.24.0 首次 tag 即因此失败）。

## 插件签名密钥

官方插件包与插件目录都用 Ed25519 签名，客户端只用宿主内置公钥验签。

1. 生成密钥对（只做一次；私钥不要提交，放 `.local/maintainer/` 或发布环境 Secret）：

   ```powershell
   python scripts/release/generate_plugin_key.py --key-id bandscope-official-2026 ^
       --output .local/maintainer/plugin-signing-key.pem
   ```

2. 把脚本打印的公钥条目填进 `bandscope/kernel/trust.py` 的 `TRUSTED_PLUGIN_KEYS`，随宿主一起发布；同时保持 `bandscope/builtin/updates/trust.py` 中同名内置公钥一致（更新侧验签使用该副本）。
3. 在仓库 Secrets 里配置 `PLUGIN_SIGNING_KEY`（Base64 的 32 字节私钥种子，或 PKCS#8 PEM）与 `PLUGIN_SIGNING_KEY_ID`；发布脚本从环境变量 `BANDSCOPE_PLUGIN_SIGNING_KEY` / `BANDSCOPE_PLUGIN_SIGNING_KEY_ID` 读取（工作流已做映射）。
4. 验证：`python scripts/release/sign_plugin.py --check-only`。这一步会同时确认“用来签名的私钥”与“仓库内置的公钥”是同一对；对不上就失败，不会先发一个客户端必然拒收的包。

**当前状态**：内置公钥 `bandscope-official-2026` 内置在 `bandscope/kernel/trust.py` 与 `bandscope/builtin/updates/trust.py`，仓库 Secrets（`PLUGIN_SIGNING_KEY`、`PLUGIN_SIGNING_KEY_ID`）已配置，私钥的受控副本在 `.local/maintainer/plugin-signing-key.pem`（不提交）。发布工作流仍会在「Check the plugin signing key」一步核对私钥与内置公钥是同一对，对不上就失败——这是刻意的门禁（正式发布必须签名），不是可以跳过的检查。

密钥轮换：新公钥要随宿主更新部署后才能签新包；旧公钥按明确的支持期保留在 `TRUSTED_PLUGIN_KEYS` 里，目录不能自行添加可信公钥。私钥丢失后无法再签出客户端认可的包，只能换新密钥并等宿主更新到位。

## Windows 构建

```powershell
python -m pip install pyinstaller
python -m PyInstaller --noconfirm packaging/pyinstaller/ARPES_3dMAP.spec
& "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" /DAppVersion=2.0.0 /DBuildFlavor=CPU packaging\windows\BandScope.iss
```

NVIDIA 环境安装 `requirements-gpu-cu13.txt`，使用 `packaging/pyinstaller/ARPES_3dMAP_gpu.spec` 和 `/DBuildFlavor=NVIDIA`。CPU 与 NVIDIA 依赖建议使用独立虚拟环境。

PyInstaller 产物在 `dist/`，安装器与插件包在 `release/`。图标来源为 `assets/app.ico`。spec 以自身位置解析源码与资源，不依赖构建时的当前目录；安装器相对配置文件解析 `dist` 和 `release`。

验证构建可通过 `--workpath .local/build-validation --distpath .local/dist-validation` 使用独立输出；标准安装器默认仍读取根目录 `dist`。

**本地 `release/` 清理（2026-10-20 约定）**：发布结束后只保留历次上传状态/审计记录 `.matelab-publish-*.json`；安装包、`.sha256`、`.bsplugin`、`.sig`、`plugins-index.json`、`release-notes-*.txt` 等其余产物都可以删除。正式产物在 GitHub Release，CI 可重新下载，不要用 `release/` 充当长期归档；该目录本身也不提交。

### 安装与存储验收

以下为验收步骤。每种构型分别记录安装器来源、版本、安装目录、用户数据与缓存的实际位置及结果。使用独立测试账户和合成资料，不操作维护者日常数据。

1. 打包前检查冻结目录。排除运行时生成的 `UserData`、`Cache` 和 `.bandscope-*` 工作文件。Inno Setup 只清理清单列明的程序文件和 `_internal`，禁止对安装根目录做递归清理。确认 CPU 和 NVIDIA 均通过静态审计及断网空目录启动。
2. 在交互桌面首次安装到当前用户可写的非系统盘，核对安装路径可选。启动时不传 `--data-root`，确认默认用户数据和缓存目录都在程序旁。再覆盖升级、互换 CPU 与 NVIDIA 构型、卸载和重装。核对程序文件更新，用户设置、插件、会话、定标派生 NPZ 和缓存仍保留。记录账户下 `%LOCALAPPDATA%\BandScopeStorage\locations.json` 的选址结果。
3. 用独立的旧版配置分别验收迁移、继续使用原位置和稍后处理。迁移时核对另一个实例在用、目标空间不足、外置盘断开与复制中断的提示和恢复操作。新位置正常启动后，先保留旧副本，核对仅旧版存在和已修改的文件可另存且不会被移除。再单独验证移除已核实副本。更改缓存目录时检查新任务写入新位置、原缓存保留供核对。
4. 从应用内下载并启动安装器。成功安装后核对 `%LOCALAPPDATA%\BandScope\installation-receipts\<下载编号>.ini`，检查任务编号、版本、构型、来源路径、安装目录以及安装器和新程序摘要与运行实例一致。新程序正常启动并完成迁移验证后才回收匹配的自动下载包。取消安装、缺失回执、文件被替换或从外部手动安装时应保留没有充分依据的下载文件。

## 发布环境与代理切换

GitHub 与 MatElab 的网络路径相反，发布流程必须按顺序等待维护者切换代理，不能假定一次配置能同时完成两步。

- **GitHub（代理开启）**：本机通过代理访问 GitHub；系统代理写在
  `HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings`（实测 `127.0.0.1:7897`），
  但 `git` 不读取系统代理，推送分支与标签要显式传：

  ```powershell
  git -c http.proxy=http://127.0.0.1:7897 -c https.proxy=http://127.0.0.1:7897 push origin main
  git -c http.proxy=http://127.0.0.1:7897 -c https.proxy=http://127.0.0.1:7897 push origin vX.Y.Z
  ```

  未带代理时实测报 `Failed to connect to github.com port 443`。
- **MatElab（代理关闭）**：`eln.iphy.ac.cn:61262` 是所内直连，代理开启时连不上。
  GitHub Release 与安装包校验完成后必须停下，**等待维护者关闭代理**，再执行在线发布；
  不能在代理仍开启时反复重试，也不要自行切换维护者的代理。
- **收尾提交（代理再次开启）**：MatElab 发布完成后通常还有计划/交接文档要提交；
  推送需要维护者重新开启代理。代理仍关闭时保留本地提交并明确告知「待补推」，
  不得写成已推送——v1.14.4 发布时就是这种状态。
- **状态检查**：`gh` CLI 在本机未安装；CI 进度与 Release 资产可用网页
  （`/actions/runs/<id>`、`/releases/expanded_assets/vX.Y.Z`）检查。
  匿名 GitHub API 常被共享出口 IP 限流，不要依赖轮询 API 判断构建结果。
- **MatElab 凭证**：`publish_matelab.py` 依次取命令行 `--username/--password`、
  环境变量 `MATELAB_USER`/`MATELAB_PASSWORD`，最后才交互输入；也可以只读使用应用
  「更新设置」里已保存的账号（registry `updates/matelab_username` /
  `updates/matelab_password_b64`，`publish_matelab_driver.py` 会自行读取）。
  中文用户名不要经 cmd／PowerShell 环境变量或跨进程命令行传递：控制台代码页会把
  它转成乱码，服务器返回「用户不存在」。需要复用已保存账号时，在同一 Python 进程
  里读 QSettings 后直接调用 `publish_matelab.main(argv)`，或改用 driver。
  任何情况下都不把密码写进仓库、日志或提交。

## CI 与正式发布

- 普通提交和 PR 运行共享测试工作流；版本标签 `vX.Y.Z` 触发发布工作流。
- 测试任务失败时不会创建 Release，可以修正后把标签改指新提交再推：`git tag -f vX.Y.Z <commit>` 加 `git push --force origin vX.Y.Z`。一旦 Release 已经创建就不要再移动标签，改发补丁版本（v1.22.2 的插件目录冲突、v1.23.0 的依赖版本断言都是先在 tag 上失败，再移动标签重跑）。
- 标签、普通提交与 PR 共用 `.github/workflows/tests.yml`。标签额外运行 `check_release_version.py`，核对宿主、内核、产品清单、契约、随附插件目录、两处信任公钥、安装器和 README。然后编译（`compileall -q bandscope plugins scripts tests start.py`），再以 `BANDSCOPE_INVARIANTS_STRICT=1` 运行架构不变量守护 `tests.architecture.test_pluginization_invariants`，最后按 `tests/` 子目录逐个 `python -m unittest discover -s "tests/$d" -t .` 分段回归（跳过 `support` 与 `__pycache__`）。单进程连续跑大量 Qt/VTK 测试可能被原生崩溃静默打断，分段多进程是刻意安排。
- 发布先检查标签与源码版本一致，再运行完整测试，构建 CPU / NVIDIA 安装包和独立插件包。
- 插件任务按顺序执行：用 `scripts/release/build_plugin.py`（→ `bandscope.kernel.packaging`）打包 4 个官方插件（`flat_band_opacity`、`edc_waterfall`、`integral_demo`、`voxel_swarm_intro`）→ 校验签名密钥与内置公钥匹配（`scripts/release/sign_plugin.py --check-only`，使用 `bandscope.kernel.trust`）→ 签名插件包 → 用 `scripts/release/build_plugin_catalog.py` 验签上一版目录并生成 `plugins-index.json`（→ `bandscope.builtin.updates.catalog`、`bandscope.kernel.packaging.inspect_package`、`bandscope.kernel.trust`）→ 签名目录 → 用 `publish_matelab.py --plugins-only --dry-run` 离线核对文件集、签名、大小与摘要。任一环节失败都不发布。构建脚本会打印本次针对的宿主版本与支持接口集合（`SUPPORTED_API_VERSIONS=("2.0",)`）；旧 1.x 包不再构建、不再进入目录。
- 打包**必须可复现**：`.bsplugin` 的 zip 条目使用固定时间戳，摘要只由文件内容决定。历史版本沿用源文件 mtime，CI 的 checkout 又把它设成运行时刻，同一份源码每次发布会得到不同摘要，聚合上一版目录时会被「同 id/version 内容必须一致」判成内容被替换而失败——发生在标签推上去之后，只能再发一个补丁版本。插件源码没变时不要顺手改包内文件的编码或行尾，行尾差异同样会改变摘要。
- **本机与线上的摘要口径**（v1.13.0 实测）：`.bsplugin` 的压缩字节取决于打包环境的 zlib/Python 版本。同一份源码，CI（Python 3.12，CRLF checkout）与本机（Python 3.14）打出的包**逐条目内容一致**（CRC、解压尺寸、行尾、条目顺序相同），但压缩后字节不同，sha256 因此不同。跨版本聚合依赖的是 CI 每次重建摘要稳定（例如 `flat_band_opacity 1.2.2` 在 v1.12.5 与 v1.13.0 两次 CI 打包中摘要相同，聚合通过）；本机重建的摘要**不能**与线上目录逐字比对，只能用来核对内容（条目 CRC/大小）与本地回归。
- Windows 构建由 `packaging/pyinstaller/ARPES_3dMAP.spec`（CPU）与 `packaging/pyinstaller/ARPES_3dMAP_gpu.spec`（NVIDIA）收集 `bandscope.builtin` / `bandscope.contracts` / `bandscope.kernel` 子模块与随附插件数据文件，并验证基础包不含外部 `plugins/` 源码。`packaging/windows/BandScope.iss` 的默认 `AppVersion` 与源码版本保持同步。
- Windows 安装器签名脚本位于 `scripts/release/sign_windows.ps1`；所需 Secrets 为 `WINDOWS_SIGNING_PFX_BASE64`、`WINDOWS_SIGNING_PFX_PASSWORD`，可选 `WINDOWS_SIGNING_ROOT_CERT_BASE64`（自签证书的公开根证书），时间戳变量为 `WINDOWS_TIMESTAMP_URL`。脚本在缺 `WINDOWS_SIGNING_PFX_BASE64` 时**直接失败**，不再静默产出未签名安装器；确需发布未签名版本时显式设置仓库变量 `WINDOWS_SIGNING_ALLOW_UNSIGNED=1`。自签证书链在本机不受信任时 `signtool verify /pa` 必然失败，脚本会先把公开根证书装进本机信任库再验签、验签后移除；同一份公开证书以 `BandScope-Code-Signing-Cert.cer` 作为 Release 资产发布，供用户导入「受信任的根证书颁发机构」后让 Windows 显示可信发布者。客户端 `bandscope/app_metadata.py` 的 `TRUSTED_SIGNER_CERT_SHA256` 目前仍为空：钉扎要求安装包签名状态为 `Valid`，自签证书在未导入根证书的机器上不满足该条件，贸然钉扎会让这些用户无法通过应用内更新；换成公共 CA 证书后再启用钉扎。
- GitHub Release 包含两个安装器、4 个官方插件包及对应 `.sha256`、`.bsplugin.sig`，以及目录 `plugins-index.json` 与 `.sig`。发布动作仍由维护者推送标签触发，文档整理不创建或推送标签。
- 标签 CI 必须下载上一版稳定 Release 的 `plugins-index.json` 和 `.sig`。保留 `--merge` 参数名，用已验签目录核对同一插件不能降级、同版不能换内容，默认修订号为上一版加一。缺文件、验签失败或修订号未递增均阻断发布。新目录只列本次四个包，每个 ID 一个版本，1.x 和旧版 2.x 资产仍在原 Release。这样两个源都能只用本次文件完成发布。不要绕过目录检查重试。
- 两种构型在 Inno Setup 前分别执行 `scripts/validation/qa_wave6/qa6/frozen_static_check.py`，检查 15 个随附插件、清单、资源、外部插件泄漏及 CUDA 运行库。CI 对冻结程序临时阻断出站连接，在空目录执行 `--smoke --data-root`，超时或非零退出均失败。离屏首启不能证明真实显示器上的渲染效果或 CUDA 计算正确。
- CPU 和 NVIDIA 构型均排除 CPython 可选的 `_wmi` 扩展，静态审计发现该扩展时失败。冻结程序可能在进入应用主函数之前就查询平台信息，Windows 管理服务无响应会阻塞启动。冻结包使用标准库内置的 Windows 本机查询回退。空目录首启时清除开发环境的 `PYTHONPATH` 和 `PYTHONHOME`，避免启动依赖开发环境。
- **Wave 5 收口未执行项**：NVIDIA 构建、冻结包与断网首启、真实 `deepseek-flash` 模型联调、真实 Blender `.blend` 导出回读、真实 Illustrator `.ai` 转换由 R0 在 Merge Gate 5 验收，本文档不记为已通过。

## GitHub 发布后与 2.0 首发验收

1. 从同一 Release 下载 CPU、NVIDIA 安装器、四个插件包、对应 SHA-256、插件签名和签名目录。按边车逐个核对摘要，使用下方完整 MatElab 命令加 `--dry-run` 检查文件集。只做离线检查时无需切换代理。
2. 用上一正式版客户端检查更新，核对版本、资产名称、大小和 SHA-256，下载并验证安装器签名。在隔离配置中使用新客户端从 GitHub 获取目录并验签，下载、安装、启用至少一个官方插件，重启后复核。
3. 2.0 首发额外使用装有 1.x 插件的 v1.28.0 测试环境实际升级。确认旧插件没有执行，能看到不兼容提示，主程序和核心服务正常启动，能从目录安装 2.0 兼容版并完成启停、卸载。另在干净环境断网启动两种安装版并检查基础功能。记录实测环境和结果，未完成项保留在交接中。
4. GitHub 核对完成后显式等待维护者关闭代理，再进行 MatElab 在线操作。沿用首次插件链路验签例外和常规免回传约定。

## MatElab 更新源发布

除 GitHub 外，正式版还可发布到 MatElab（物质科学电子实验室）更新源，供所内用户在软件内切换使用。发布约定与客户端解析逻辑见 `bandscope/builtin/updates/matelab_source.py` 顶部 docstring；发布脚本 `publish_matelab.py` / `publish_matelab_driver.py` 已改用 `bandscope.builtin.updates.{catalog,trust,update_service,matelab_source}` 与 `bandscope.kernel.trust`。

**发布前确认系统代理已关闭**（见「发布环境与代理切换」）；代理开启时该地址不可达，脚本会在登录或上传阶段失败。

**完成判定（2026-10-20 约定）**：安装包上传完成、发布记录创建成功后，MatElab 发布即视为结束，不再从服务器下载回来复验。上传前的本地校验仍按第 3 步使用 CI `.sha256` 边车完成；上传脚本会核对服务器回传的整包 hash。GitHub 源仍按客户端逻辑做发布后只读验证。插件链路首次发布时例外：经客户端完整下载一个插件包并验签一次（`python scripts/validation/verify_matelab_release.py download-plugin --plugin-id <id>`），之后沿用同一约定。

一次性准备：在 MatElab 上创建发布记录本（默认 `BandScope发布`）。发布脚本通过「创建空记录 + 数据更新」接口直接搭建记录结构（「manifest」「安装包」「插件」三个模块），不需要预先建模板。

发布命令：

```powershell
python scripts/release/publish_matelab.py --version 2.0.0 `
    --installer CPU=release/BandScope-2.0.0-Windows-x64-CPU-Setup.exe `
    --installer NVIDIA=release/BandScope-2.0.0-Windows-x64-NVIDIA-Setup.exe `
    --notes release/release-notes-2.0.0.txt `
    --catalog release/plugins-index.json
```

凭证取 `--username/--password`、`MATELAB_USER`/`MATELAB_PASSWORD` 环境变量或交互输入。安装包按官方分片接口上传（单片 8 MiB，带整包 SHA-256），随后以 `#file{name}` 引用创建发布记录；同一版本重复发布会因记录 uid 冲突被拒绝，需先在网页端删除旧记录。

官方插件目录与插件包（`--catalog`，默认从目录所在目录取包，可用 `--plugin-dir` 指定）放在同一记录的「插件」模块里。脚本上传前会校验目录与各包签名、核对每个包与签名文件的大小及 SHA-256、目录声明的宿主版本与 `--version` 一致，并逐个比对服务器回传摘要；`--dry-run` 只做本地校验并打印清单；`--attach-plugins` 给既有记录追加「插件」模块（不重传安装包，记录已有该模块时拒绝）；`--plugins-only` 用于不带安装包的测试记录。目录字节与 GitHub Release 上的完全相同，客户端按文件名在记录里解析。

实测注意（2026-10-16 首次实发）：

- 文件项的 `filename` 取上传时 multipart 里的文件名；若传错，可用 `eln_api/update` 的 `modify` 命令以 `#hash{文件名,sha256}` 引用改写，无需重传。
- `delModule` 命令的 `name` 是字符串（官方文档误写为数组）。
- 客户端按记录标题或关键词识别发布记录，标题固定为 `BandScope vX.Y.Z`。

用户侧：从右上角齿轮进入「设置 → 应用管理 → 更新设置」，选中左侧二级页即显示内嵌面板，不再打开独立更新窗口；在同一页选择 MatElab，并可设置、更换或清除本机账号。「保存」生效后留在当前页，「取消」恢复已保存值；「检查更新」先保存当前设置再启动手动检查，主设置窗口保持打开。未设置 MatElab 账号时，手动检查会先弹出 MatElab 登录对话框；取消登录会在页内状态行与非模态提示给出明确回执（不会静默启动检查），自动检查在未配置账号时静默跳过；切换到 GitHub 会保留已保存的 MatElab 账号（除非主动清除并保存）。凭证仅存本机（密码基本混淆），token 不落盘；检查或下载更新期间禁止编辑更新源和账号，页面重新打开时也会保持禁用直到任务结束。更新源同时决定官方插件目录的来源：源为 MatElab 时，目录与插件包都从 MatElab 记录的「插件」模块按文件名取；取不到（未登录、记录里没有插件模块、网络失败）时插件页显示原因并指向更新设置，不回退 GitHub，本机缓存目录仍可浏览。

## v2.4.0 发布实测记录（2026-12-30）

修复 Windows 短路径测试和多行图例 DPI 测量后，[标签 CI](https://github.com/vergil-996/ARPES_3dMAP/actions/runs/52744794697) 全部通过。按本次授权保持规则代理开启，GitHub 和 MatElab 均已发布。详见 [v2.4.0 发布交接](../handoffs/v2.4.0-release.md)。

## v2.2.2 发布实测记录（2026-12-25）

首次标签 CI 在 Matplotlib 3.11.2 下发现图例定位失败，尚未创建 Release。修复跨 DPI 测量时的图例锚点后，按流程更新标签，[第二次 CI](https://github.com/vergil-996/ARPES_3dMAP/actions/runs/51787979652) 六个作业全部通过。本次维护者明确允许保持规则代理开启，MatElab 发布进程对所内域名直连，两个源均已发布。详见 [v2.2.2 发布交接](../handoffs/v2.2.2-release.md)。

## v2.2.1 发布实测记录（2026-12-25）

[标签 CI](https://github.com/vergil-996/ARPES_3dMAP/actions/runs/51754613977) 六个作业通过。规则代理保持开启，GitHub API 直连避开共享出口限流。MatElab 首次上传 NVIDIA 包时连接重置，改用驱动的 `resume-nvidia` 步骤从头分片上传，后续按已保存进度续传成功。两个源已发布相同文件，详见 [v2.2.1 发布交接](../handoffs/v2.2.1-release.md)。

## v2.2.0 发布实测记录（2026-12-25）

[标签 CI](https://github.com/vergil-996/ARPES_3dMAP/actions/runs/51728766394) 全部通过，GitHub 与 MatElab 已发布相同的安装器和插件文件。规则代理保持开启。Windows 本机回归设置 `PYTHONUTF8=1` 与 CI 一致，避免重定向日志时出现 GBK 编码错误。详见 [v2.2.0 发布交接](../handoffs/v2.2.0-release.md)。

## v2.1.0 发布实测记录（2026-12-24）

- **范围**：页面级多维去噪管线（1D/2D/3D/4D、祖先锁定与同步）、三态显示平滑、色带全视图联动与路径切片出版改进。
  详细改动与验收见 [v2.1.0 发布交接](../handoffs/v2.1.0-release.md)。
- **本机验证**：严格模式架构守护 53 项；按目录全量回归 3,397 项（architecture 53、builtin 1878、core 284、
  exporting 232、integration 104、kernel 139、plugins 213、processing 175、release 20、rendering 214、ui 85）；
  发布预检 135 项、插件发布预检 57 项与 Agent 工具目录审查（19 插件、101 工具、0 缺失）通过；
  `integration` 未加 `BANDSCOPE_SMOKE` 直接通过；`git diff --check` 干净。
- **CI**：首次标签 run 51471202624 在新增测试 `test_denoise_page_scoped.py` 的 Windows 临时文件清理处失败，
  Release 尚未创建；关闭测试 `np.load` 句柄并允许清理忽略瞬时占用后移动标签。重跑 run 51474877626
  六个作业全部成功（00:38:31Z–01:07:18Z，约 28 分 47 秒）；Release「BandScope v2.1.0」共 19 个资产。
  CPU 安装器 157,891,248 B（sha256 `5fc139a2…`）、NVIDIA 1,153,823,560 B（`7df3f1c3…`）；
  两个安装器 `Get-AuthenticodeSignature` 为 `Valid`，公开证书 SHA-256 为 `995ac08b…`。
  官方插件包内容不变（`edc_waterfall` 2.0.1，其余三个 2.0.0）；目录修订号 8 → 9、宿主 2.1.0。
- **GitHub 后校验**：19 个资产与 API 摘要、6 个 `.sha256` 边车一致；4 个插件包与目录验签通过；
  客户端从 2.0.7 发现 2.1.0（两种构型文件集一致）；隔离环境经客户端目录下载安装 `flat_band_opacity 2.0.0`
  并在重启后复核。MatElab 发布命令 `--dry-run` 通过。
- **MatElab**：记录「BandScope v2.1.0」（uid `bandscope-release-2.1.0`）；规则代理开启且未改配置，
  MatElab 直连可用，未切换代理。CPU 67.1 s、NVIDIA 425.7 s，服务器回传整包 hash 与 CI 边车一致；
  插件模块 10 个文件摘要逐个一致；只读核对从 2.0.7 检查到 2.1.0（两种构型文件名/大小/SHA-256 一致）；
  按 2026-10-20 约定未做安装包回传下载复验。

## v2.0.7 发布实测记录（2026-12-23）

- **范围**：插件扩展能力改进（受控扩展点、跨插件依赖、共享扩展目录与受控调用、15 个随附插件开放能力）
  与 Agent Harness 精简。详细改动与验收见 [v2.0.7 发布交接](../handoffs/v2.0.7-release.md)。
- **本机验证**：严格模式架构守护 53 项；按目录全量回归 3,371 项（architecture 53、builtin 1857、core 284、
  exporting 230、integration 104、kernel 139、plugins 213、processing 172、release 20、rendering 214、ui 85）；
  发布预检 135 项、插件发布预检 57 项与 Agent 工具目录审查（19 插件、101 工具、0 缺失）通过；
  `integration` 未加 `BANDSCOPE_SMOKE` 直接通过；`git diff --check` 干净。
- **CI**：首次标签 run 51294674309 的 test 作业在安装 PyQt5 5.15.12 后出现多个目录的 Qt 访问违例；
  固定 `PyQt5>=5.15,<5.15.12`（提交 `f874449`）并在 Release 创建前移动标签。重跑 run 51299702548
  六个作业全部成功（09:37:04Z–10:07:07Z，约 30 分 03 秒）；Release「BandScope v2.0.7」共 19 个资产。
  CPU 安装器 157,803,304 B（sha256 `82e6cbc6…`）、NVIDIA 1,153,751,544 B（`b35e706a…`）；
  两个安装器 `Get-AuthenticodeSignature` 为 `Valid`，公开证书 SHA-256 为 `995ac08b…`。
  官方插件包内容不变（`edc_waterfall` 2.0.1，其余三个 2.0.0）；目录修订号 7 → 8、宿主 2.0.7。
- **GitHub 后校验**：19 个资产与 API 摘要、6 个 `.sha256` 边车一致；4 个插件包与目录验签通过；
  客户端从 2.0.5 发现 2.0.7（两种构型文件集一致）；隔离环境经客户端目录下载安装 `flat_band_opacity 2.0.0`
  并在重启后复核。MatElab 发布命令 `--dry-run` 通过。
- **MatElab**：记录「BandScope v2.0.7」（uid `bandscope-release-2.0.7`）；规则代理开启时 TCP 与 HTTP 均直连可用，
  未切换代理。CPU 48.2 s、NVIDIA 443.5 s，服务器回传整包 hash 与 CI 边车一致；插件模块 10 个文件摘要逐个一致；
  只读核对从 2.0.5 检查到 2.0.7（两种构型文件名/大小/SHA-256 一致）；按 2026-10-20 约定未做安装包回传下载复验。
  `git` 标签推送与资产下载在直连失败时显式使用 `127.0.0.1:7897`。

## v2.0.5 发布实测记录（2026-12-21）

- **范围**：Agent 任务完成判定、写入操作历史与中断恢复；二维切片悬浮定标工具、数据源卡片完整数据体导出与矢量图标。
  详细改动与验收见 [v2.0.5 发布交接](../handoffs/v2.0.5-release.md)。
- **本机验证**：严格模式架构守护 53 项；按目录全量回归 3,344 项（architecture 53、builtin 1850、core 284、
  exporting 230、integration 97、kernel 127、plugins 213、processing 172、release 20、rendering 213、ui 85）；
  发布预检 135 项、插件发布预检 57 项与 Agent 工具目录审查（19 插件、100 工具、0 缺失）通过；
  `integration` 未加 `BANDSCOPE_SMOKE` 直接通过。
- **CI**：发布工作流 run 50821171559 六个作业全部成功（约 33 分 40 秒）；Release「BandScope v2.0.5」共 19 个资产。
  CPU 安装器 157,613,848 B（sha256 `6880c327…`）、NVIDIA 1,153,512,408 B（`36c967d2…`）；
  两个安装器 `Get-AuthenticodeSignature` 为 `Valid`，公开证书 SHA-256 为 `995ac08b…`。
  官方插件包内容不变（`edc_waterfall` 2.0.1，其余三个 2.0.0）；目录修订号 6 → 7、宿主 2.0.5。
- **GitHub 后校验**：19 个资产与 API 摘要、6 个 `.sha256` 边车一致；4 个插件包与目录验签通过；
  客户端从 2.0.4 发现 2.0.5（两种构型文件集一致）；隔离环境经客户端目录下载安装 `flat_band_opacity 2.0.0`
  并在重启后复核。MatElab 发布命令 `--dry-run` 通过。
- **MatElab**：记录「BandScope v2.0.5」（uid `bandscope-release-2.0.5`）；规则代理开启时登录与上传可用，未切换代理。
  CPU 37.5 s、NVIDIA 275.3 s，服务器回传整包 hash 与 CI 边车一致；插件模块 10 个文件摘要逐个一致；
  MatElab 更新元数据只读核对从 2.0.4 检查到 2.0.5（两种构型文件名/大小/SHA-256 与 CI 一致）；
  按 2026-10-20 约定未做安装包回传下载复验。

## v2.0.4 发布实测记录（2026-12-20）

- **范围**：修复 MatElab 更新源检查更新与下载安装包使用不同客户端导致「安装包信息已过期」的缺陷。
  详细改动与验收见 [v2.0.4 发布交接](../handoffs/v2.0.4-release.md)。
- **本机验证**：严格模式架构守护 53 项；按目录全量回归 3,297 项（architecture 53、builtin 1808、core 284、
  exporting 230、integration 97、kernel 127、plugins 213、processing 167、release 20、rendering 213、ui 85）；
  发布预检 137 项、插件发布预检 56 项与 Agent 工具目录审查（19 插件、100 工具、0 缺失）通过。
  `integration` 未加环境变量时在本机自动更新检查失败弹窗处出现原生访问违例；以 `BANDSCOPE_SMOKE=1` 后 97 项通过，
  标签 CI 未加该变量并全部通过。
- **CI**：发布工作流 run 50619739370 六个作业全部成功（约 26 分 52 秒）；Release「BandScope v2.0.4」共 19 个资产。
  CPU 安装器 157,457,288 B（sha256 `539bfc1c…`）、NVIDIA 1,153,343,096 B（`74d3984c…`）；
  两个安装器 `Get-AuthenticodeSignature` 为 `Valid`，公开证书 SHA-256 为 `995ac08b…`。
  官方插件包内容不变（`edc_waterfall` 2.0.1，其余三个 2.0.0）；目录修订号 5 → 6、宿主 2.0.4。
- **GitHub 后校验**：19 个资产与 API 摘要、6 个 `.sha256` 边车一致；4 个插件包与目录验签通过；
  客户端从 2.0.3 发现 2.0.4（两种构型文件集一致）；隔离环境经客户端目录下载安装 `flat_band_opacity 2.0.0`
  并在重启后复核。MatElab 发布命令 `--dry-run` 通过。
- **MatElab**：记录「BandScope v2.0.4」（uid `bandscope-release-2.0.4`）；规则代理开启时 HTTP 直连可用，未切换代理。
  CPU 38.7 s、NVIDIA 298.6 s，服务器回传整包 hash 与 CI 边车一致；插件模块 10 个文件摘要逐个一致；
  常规回传下载复验按 2026-10-20 约定不做。为验证本版修复，额外经 MatElab 更新路径从 2.0.3 检查到 2.0.4
  并下载 CPU 安装包一次（首次网络截断，重试后通过），SHA-256 与 CI 边车一致。

## v2.0.3 发布实测记录（2026-12-20）

- **范围**：Agent 模型能力与请求恢复、工程编辑、科研分析核对、插件静态检查、任务恢复与同批只读并行；
  Blender 工程索引分组与主题刷新。详细改动与验收见
  [v2.0.3 发布交接](../handoffs/v2.0.3-release.md)。
- **本机验证**：严格模式架构守护 53 项；按目录全量回归 3,294 项（architecture 53、builtin 1805、core 284、
  exporting 230、integration 97、kernel 127、plugins 213、processing 167、release 20、rendering 213、ui 85）；
  发布预检 134 项、插件发布预检 56 项与 Agent 工具目录审查（19 插件、100 工具、0 缺失）通过。
  `integration` 本次直接通过。
- **CI**：发布工作流 run 50611750727 六个作业全部成功（约 27 分 36 秒）；Release「BandScope v2.0.3」共 19 个资产。
  CPU 安装器 157,424,944 B（sha256 `4591ca53…`）、NVIDIA 1,153,322,424 B（`941fa1fc…`）；
  两个安装器 `Get-AuthenticodeSignature` 为 `Valid`，公开证书 SHA-256 为 `995ac08b…`。
  `edc_waterfall` 升到 2.0.1，其余三个官方插件包内容不变（仍为 2.0.0）；目录修订号 4 → 5、宿主 2.0.3。
- **GitHub 后校验**：19 个资产与 API 摘要、6 个 `.sha256` 边车一致；4 个插件包与目录验签通过；
  客户端从 2.0.2 发现 2.0.3（两种构型文件集一致）；隔离环境经客户端目录下载安装 `flat_band_opacity 2.0.0`
  并在重启后复核。MatElab 发布命令 `--dry-run` 通过。
- **MatElab**：记录「BandScope v2.0.3」（uid `bandscope-release-2.0.3`）；规则代理开启时 HTTP 直连可用，未切换代理。
  CPU 37.6 s；NVIDIA 首次直传在 624 MiB 被断开，改用 `resume-nvidia` 断点续传（首轮至 1032 MiB、次轮 18.8 s 完成），
  服务器回传整包 hash 与 CI 边车一致；插件模块 10 个文件摘要逐个一致；按 2026-10-20 约定未做回传下载复验。

## v2.0.2 发布实测记录（2026-12-19）

- **范围**：Agent 通用科研分析、插件制作交互与插件崩溃保护；版本引用统一到 2.0.2。详细改动与验收见
  [v2.0.2 发布交接](../handoffs/v2.0.2-release.md)。
- **本机验证**：严格模式架构守护 53 项；按目录全量回归 3,168 项（architecture 53、builtin 1690、core 284、
  exporting 230、integration 97、kernel 122、plugins 213、processing 167、release 20、rendering 213、ui 79）；
  发布预检 134 项、插件发布预检 57 项与 Agent 工具目录审查（19 插件、98 工具、0 缺失）通过。
  `integration` 两次未加环境变量时都在自动更新检查失败弹窗处原生崩溃；以 `BANDSCOPE_SMOKE=1` 拒绝自动更新弹窗后
  97 项通过，标签 CI 未加该变量也全部通过。
- **CI**：发布工作流 run 50477372957 六个作业全部成功（约 27 分钟）；Release「BandScope v2.0.2」共 19 个资产。
  CPU 安装器 156,965,704 B（sha256 `4e9602e5…`）、NVIDIA 1,152,941,064 B（`4517514f…`）；
  两个安装器 `Get-AuthenticodeSignature` 为 `Valid`，公开证书 SHA-256 为 `995ac08b…`。
  四个官方插件包仍为 2.0.0，目录修订号 3 → 4、宿主 2.0.2。
- **GitHub 后校验**：19 个资产与 API 摘要、6 个 `.sha256` 边车一致；4 个插件包与目录验签通过；
  客户端从 2.0.1 发现 2.0.2（两种构型文件集一致）；隔离环境经客户端目录下载安装 `flat_band_opacity 2.0.0`
  并在重启后复核。MatElab 发布命令 `--dry-run` 通过。
- **MatElab**：记录「BandScope v2.0.2」（uid `bandscope-release-2.0.2`）；规则代理开启时 HTTP 直连可用，未切换代理。
  CPU 37.4 s、NVIDIA 275.8 s，服务器回传整包 hash 与 CI 边车一致；插件模块 10 个文件摘要逐个一致；
  按 2026-10-20 约定未做回传下载复验。

## v2.0.1 补丁发布实测记录（2026-12-19）

- **补发的缘由**：v2.0.0 发布时仓库没有签名证书，两个安装器都没有签名。本版功能内容与 v2.0.0 完全相同，
  只补发带 Windows 数字签名的安装包；标签 `v2.0.0` 不移动，本版用新标签 `v2.0.1`。
- **证书是自签的**：`CN=BandScope, O=ARPES_3dMAP, OU=Software Release, C=CN`，SHA-256 指纹
  `995AC08BF95F3BFBD90307065D533F034005E198B2C45FC1DAD845D401C9935F`，2026-12-19 至 2036-12-19。
  公开证书以 `BandScope-Code-Signing-Cert.cer` 作为 Release 资产发布，用户导入「受信任的根证书颁发机构」后
  发布者才显示为 BandScope；未导入时 Windows 仍提示发布者不受信任。换成公共 CA 证书后应再发一个补丁版本。
- **签名步骤改为失败即停**：缺 `WINDOWS_SIGNING_PFX_BASE64` 时不再静默跳过（v2.0.0 就是这样产出未签名安装器的），
  现在直接让构建作业失败、不创建 Release；确需发未签名版时显式设置仓库变量 `WINDOWS_SIGNING_ALLOW_UNSIGNED=1`。
- **自签链的验证办法**：本机不信任该根时 `signtool verify /pa` 必然失败，脚本先把公开根证书装进本机信任库再验签、
  验签后移除；CI 上两个安装器最终状态为 `Valid`，时间戳来自 DigiCert。
- **客户端暂不钉扎发布者**：`TRUSTED_SIGNER_CERT_SHA256` 仍为空，因为钉扎要求签名状态为 `Valid`，
  自签证书在未导入根证书的机器上不满足，钉扎会让这些用户无法应用内更新。
- **CI 实测**：发布工作流 run 50442314709 六个作业全绿（test、插件包、CPU、NVIDIA、公开证书、发布），约 26 分钟。
  四个官方插件包的 sha256 与 v2.0.0 逐字节一致（`b9280ecf…`/`76b42625…`/`e5aa1aaa…`/`2026be60…`），目录修订号 2 → 3、宿主 2.0.1。
- **MatElab**：规则代理开启时仍可直连（TCP 与 HTTP 均通），先测连通性再发布；**约定不变**——不自行切换维护者的代理。
  记录「BandScope v2.0.1」（uid `bandscope-release-2.0.1`），CPU 37.4 s、NVIDIA 274.5 s，服务器回传整包 hash 与 CI 边车一致；
  插件模块 10 个文件摘要逐个一致。

## v2.0.0 首发实测记录（2026-12-19）

- **发布前本机全量回归**（2026-12-18 起的新约定）在本次抓到 6 处问题，均在推标签前修复；`tests/builtin` 的间歇原生崩溃靠循环复跑 + 埋点定位（迟到的 Qt 信号投递给裸 Python 函数），最终改为把动画回调挂到控件的子对象（QObject 接收者）上。
- **CI 回归步骤已增强**：每个失败目录写一条 `::error::` 注解（目录名、最后开始的用例、faulthandler 崩溃栈顶），目录失败时再逐模块复跑并单独注解；没有用例的辅助模块（`NO TESTS RAN`）不占注解名额。原生崩溃（进程直接死掉、没有摘要）也能在运行页面定位，不必登录下载日志。
- **目录构建脚本**：`build_plugin_catalog.py` 的成功提示曾引用未定义的 `revision`，目录已正确写出仍以 `NameError` 退出 1；已改为从写出的目录读取生效修订号，并补走命令行（`main()`）的回归测试——既有测试只调用 `build()`，覆盖不到这条路径。
- **安装器签名**：本次仓库未配置 `WINDOWS_SIGNING_PFX_BASE64` / `WINDOWS_SIGNING_PFX_PASSWORD`，CI 的「Sign installer when certificate is configured」直接跳过，两个安装器均为 `NotSigned`（维护者裁定接受并如实记录）。插件包与目录的 Ed25519 签名与客户端验签正常。
- **MatElab**：本次实测规则代理开启时 MatElab 仍可直连（TCP 与 HTTP 均通），发布前先测连通性再决定是否需要等待；**约定不变**——不自行切换维护者的代理，需要关代理时仍显式等待。按步骤用 `publish_matelab_driver.py` 上传 CPU → NVIDIA → 插件 → 建记录，服务器回传整包 hash 与 CI 边车一致。

应用更新流程：正常应用启动（存在 Qt 应用且非 `--smoke` 冒烟启动）时，更新插件在启动 5 秒后按到期判定触发自动检查（检查间隔 12 小时；冒烟/离屏冒烟不调度、不弹窗、不阻塞）；设置页正在检查/下载或已有检查、下载、更新提示进行中时不会重复触发。自动检查断网或失败静默记录（不弹窗、不阻塞首启，仍记录检查时间），手动检查失败在状态行与对话框中给出明确原因。发现新版本时提示框包含 Release 更新说明与插件升级影响（读取已安装插件清单：内置清单 + 可定位的外部插件登记，有已验证官方目录时按目标宿主版本评估；存在会被暂停加载或兼容性无法确认的插件时默认选中「稍后」），提供「稍后 / 跳过此版本 / 一周内不再提示」，冻结安装版主按钮为「下载并安装」，源码版为「打开 Release 页面」。「跳过此版本」与「一周内不再提示（7 天）」持久化在更新设置里，仅抑制自动提示，手动检查始终提示。冻结版下载在后台线程进行，进度对话框显示已下载/总大小并可取消；下载完成后先做 SHA-256 二次校验与 Windows 数字签名核对，再弹出安装确认框，确认后启动安装程序并退出 BandScope；下载、校验或启动失败都有明确错误提示（用户主动取消下载只显示已取消状态，不报错误框）。
