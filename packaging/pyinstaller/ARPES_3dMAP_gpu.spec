# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

from pathlib import Path

REPO_ROOT = Path(SPECPATH).resolve().parents[1]

datas = []
binaries = []
# 2.0：随附插件、契约与内核模块由内核按产品清单动态发现/导入，PyInstaller 的静态
# 分析看不到它们，这里显式收集。外部 plugins/ 绝不进入基础安装包（见
# assert_no_extension_sources）。旧 API 1–7 与 3 个根目录兼容模块已在 Wave 5 清退。
#
# 两点必须显式处理：
# 1) spec 执行期 sys.path 里没有仓库根，PyInstaller 的 is_package() 会把 bandscope.*
#    判为「非包」，collect_data_files 整包跳过（构建日志 WARNING），随附清单与各插件
#    plugin.json 因此缺失，冻结包首启只能进安全模式。
# 2) 2.0 内核按目录路径加载随附插件（entry.py 走 spec_from_file_location），所以 builtin
#    的 .py 必须落盘；共享纯库（core/processing/rendering/ui/exporting）只被插件绝对导入、
#    静态分析看不到，必须进 PYZ。
import sys
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

hiddenimports = ['graphlib']  # imported by CuPy's compiled backend
for _package in (
    'bandscope.builtin', 'bandscope.contracts', 'bandscope.kernel', 'bandscope.app',
    'bandscope.core', 'bandscope.processing', 'bandscope.rendering', 'bandscope.ui',
    'bandscope.exporting',
):
    hiddenimports += collect_submodules(_package)
hiddenimports += ['bandscope.app_metadata']

# builtin 的 .py 与清单按原目录结构落盘（collect_data_files 的 include_py_files=True 反而
# 会排除 .json 等非 Python 后缀，因此这里直接遍历目录）。
_builtin_root = REPO_ROOT / 'bandscope' / 'builtin'
for _path in sorted(_builtin_root.rglob('*')):
    if not _path.is_file() or '__pycache__' in _path.parts or _path.suffix in ('.pyc', '.pyo'):
        continue
    _relative = _path.relative_to(REPO_ROOT / 'bandscope')
    datas.append((str(_path), ('bandscope/' + _relative.parent.as_posix()).rstrip('/')))
hiddenimports += collect_submodules('skimage')
hiddenimports += collect_submodules('pywt')
# CuPy imports some compiled backend modules from Cython. PyInstaller cannot
# discover those imports by scanning the Python entry point.
for package in ('siui', 'pyvista', 'pyvistaqt', 'vtk', 'matplotlib', 'cupy', 'cupyx', 'cupy_backends', 'cuda',
                'cryptography'):
    package_data, package_binaries, package_hiddenimports = collect_all(package)
    datas += package_data
    binaries += package_binaries
    hiddenimports += package_hiddenimports
# Collect under the original namespace so Analysis can merge dependencies
# discovered by scanning extension modules with files from the NVIDIA wheels.
datas += collect_data_files('nvidia', include_py_files=True)
datas += [
    (str(REPO_ROOT / 'assets' / 'app.ico'), 'assets'),
    (str(REPO_ROOT / 'assets' / 'ui'), 'assets/ui'),
    (str(REPO_ROOT / 'bandscope' / 'exporting' / 'blender_script.py'), 'bandscope/exporting'),
]


def assert_no_extension_sources(analysis):
    """基础安装包不得含有扩展源码。

    扩展以 .bsplugin 单独发布、安装在用户目录；plugins/ 只是打包插件的源。
    整目录收集或误加 hiddenimports 都会把插件代码混进基础包，这里直接让构建
    失败，而不是等到发布后才发现。
    """
    plugin_root = (REPO_ROOT / 'plugins').resolve()
    leaked = sorted(
        name for name, path, _kind in list(analysis.datas) + list(analysis.pure)
        if name == 'plugins' or name.startswith('plugins.')
        or (path and Path(path).resolve().is_relative_to(plugin_root))
    )
    if leaked:
        raise SystemExit(f'Base package must not contain extension sources: {leaked[:5]}')


a = Analysis(
    [str(REPO_ROOT / 'start.py')],
    pathex=[str(REPO_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Use the same nonblocking platform lookup as the CPU build.
    excludes=['_wmi'],
    noarchive=False,
    optimize=0,
)
assert_no_extension_sources(a)


def cuda_wheel_layout(entries):
    # cuda-pathfinder searches site.getsitepackages(). CuPy derives the CUDA
    # root from site-packages/nvidia/cuXX. Relocate *after* dependency analysis
    # so scanned CUDA DLLs are not copied to a second tree under _internal.
    for destination, source, kind in entries:
        if Path(destination).parts[0].lower() == 'nvidia':
            destination = str(Path('Lib/site-packages') / destination)
        yield destination, source, kind


pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='BandScope_NVIDIA',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=[str(REPO_ROOT / 'assets' / 'app.ico')],
)
coll = COLLECT(
    exe,
    list(cuda_wheel_layout(a.binaries)),
    list(cuda_wheel_layout(a.datas)),
    strip=False,
    upx=True,
    upx_exclude=[],
    name='BandScope_NVIDIA',
)
