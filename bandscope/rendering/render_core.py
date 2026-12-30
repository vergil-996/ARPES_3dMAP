import numpy as np
import vtk
import pyvista as pv
from matplotlib import colormaps, transforms as mtransforms
from matplotlib.cm import ScalarMappable
from matplotlib.colors import PowerNorm, to_rgba
from PIL import Image
from vtkmodules.util.numpy_support import numpy_to_vtk

import bandscope.ui.theme as theme
from bandscope.core.display_style import (
    normalize_display_smoothing,
    resolved_render_quality,
    smoothing_2d_params,
)
from bandscope.processing.volume_intro import RevealCursor, glide_factor, reveal_factor
from bandscope.processing import display_transfer
from bandscope.rendering.color_mapping import LeveledColormap
from bandscope.rendering.rotation_grid import volume_clip, volume_matrix


def set_volume_rotation(actor, angle, bounds, spacing):
    """Rotate the scalar lattice in world space, leaving the axes fixed."""
    if not angle:
        actor.SetUserMatrix(None)
        return
    matrix = vtk.vtkMatrix4x4()
    matrix.DeepCopy(volume_matrix(angle, bounds, spacing).ravel())
    actor.SetUserMatrix(matrix)


def build_volume_grid(shape, data_bounds, spacing, *, masked=False):
    """体渲染网格；掩膜路径用零基 extent，ROI 起点写进 origin。

    非零 extent 与 ``SetMaskInput`` 一起使用时，NVIDIA 驱动会在渲染阶段访问
    越界（本机稳定复现：先拖动裁剪、再裁空，nvoglv64.dll 0xc0000005，崩溃点
    就在 ``plotter.render()``）。掩膜路径因此回到零基 extent：世界坐标由
    ``origin + index * spacing`` 给出，与非零 extent 的表示逐个采样点等价，
    只是 VTK 内部贴图不再带起始索引偏移。无掩膜路径保持原有表示，避免重新
    引入旧注释里记录过的整体 origin 偏移问题。
    """
    grid = pv.ImageData()
    grid.spacing = tuple(float(value) for value in spacing)
    if masked:
        grid.extent = tuple(value for size in shape[:3] for value in (0, int(size) - 1))
        grid.origin = tuple(
            float(data_bounds[2 * axis]) * float(spacing[axis]) for axis in range(3)
        )
    else:
        grid.extent = tuple(int(value) for value in data_bounds)
        grid.origin = (0.0, 0.0, 0.0)
    return grid


def configure_volume_mask(volume, grid, data):
    """Hide missing voxels explicitly; NaNs alone are unreliable in VTK textures.

    网格必须已经是零基 extent（见 ``build_volume_grid``）：掩膜结构从网格复制，
    带非零起始索引会让驱动崩溃。
    """
    if not hasattr(volume.mapper, "SetMaskInput"):
        return
    finite = np.isfinite(data)
    if np.all(finite):
        volume.mapper.SetMaskInput(None)
        return
    mask = pv.ImageData()
    mask.CopyStructure(grid)
    mask.point_data["mask"] = finite.astype(np.uint8).ravel(order="F")
    volume.mapper.SetMaskTypeToBinary()
    volume.mapper.SetMaskInput(mask)


# ---------------------------------------------------------------------------
# 空间透明度通道
#
# VTK 的体渲染按“标量值 → 不透明度”查表，同一强度在任何能量处必然得到相同
# 透明度。要让透明度还能随能量变化，需要第二个分量：vtkVolumeProperty 的
# IndependentComponents 关闭时，二分量数据的第一个分量进颜色传递函数、第二个
# 分量进标量不透明度传递函数（见 vtkVolumeProperty::SetIndependentComponents
# 文档）。因此宿主把“最终不透明度”写进第二个分量，颜色仍由第一个分量决定，
# 原始强度数组保持逐位不变。
#
# 注意本版本 VTK 的 IndependentComponents 默认为 On：单分量体数据必须保持 On，
# 二分量通道必须显式关掉，否则每个分量会各自查表。
# ---------------------------------------------------------------------------


def opacity_ramp_points(opac_mode, level_info):
    """现有“强度 → 不透明度”折线的采样点，供一维查表和逐体素求值共用。"""
    return display_transfer.opacity_ramp_points(opac_mode, level_info)


def normalize_opacity_multiplier(multiplier, energy_length):
    """把插件给的倍率规整成与能量轴等长、非负、有限的一维数组。"""
    if multiplier is None:
        return None
    values = np.asarray(multiplier, dtype=np.float64).reshape(-1)
    if values.size != int(energy_length):
        raise ValueError(
            f"Opacity multiplier length {values.size} does not match the "
            f"energy axis length {int(energy_length)}."
        )
    if not np.all(np.isfinite(values)):
        values = np.nan_to_num(values, nan=0.0, posinf=0.0, neginf=0.0)
    return np.maximum(values, 0.0).astype(np.float32)


def identity_opacity_function():
    """二分量模式下的不透明度传递函数：第二个分量本身就是最终 alpha。

    必须先于查色表操作之外的顺序调用：PyVista 的 ``apply_cmap`` 会用查色表重建
    体属性的不透明度折线，先设会被覆盖回“强度 → 不透明度”。
    """
    function = vtk.vtkPiecewiseFunction()
    function.AddPoint(0.0, 0.0)
    function.AddPoint(1.0, 1.0)
    return function


def attach_volume_alpha(volume, grid, source, multiplier, opac_mode, level_info):
    """给任意体渲染 actor 装上独立 alpha 通道；返回通道对象（调用方需持有）。

    主视图与离屏导出共用这一条路径，保证屏幕和图片采用同一 alpha 语义。
    """
    channel = VolumeAlphaChannel(volume, grid, source)
    channel.apply(multiplier, opac_mode, level_info, ("volume-alpha",))
    volume.GetProperty().SetScalarOpacity(identity_opacity_function())
    return channel


class VolumeAlphaChannel:
    """独立透明度通道：二分量缓冲区 + VTK 数组 + 与单分量网格的切换。

    生命周期由宿主控制；插件只提供一维倍率，三维 alpha 由宿主一次性生成，
    不随插件条目数量增长。缓冲区复用，参数变化时只改写第二分量。

    额外内存 = 8 字节/体素（intensity + alpha 各 float32）。这是本功能唯一按
    体素规模增长的缓冲区：单分量渲染时为 4 字节/体素，开启插件后翻倍。副本不
    入 ROI/去噪缓存，随场景一起释放。
    """

    def __init__(self, volume, grid, source, finite_flat=None):
        self.volume = volume
        self.grid = grid
        self.finite_flat = finite_flat
        plane = int(grid.dimensions[0]) * int(grid.dimensions[1])
        self._plane = max(plane, 1)
        self.buffer = np.empty((int(source.size), 2), dtype=np.float32)
        self.buffer[:, 0] = self._as_flat(source)
        self.buffer[:, 1] = 0.0
        self.vtk_array = numpy_to_vtk(self.buffer, deep=False)
        self.vtk_array.SetName("values")
        self.grid_alpha = pv.ImageData()
        self.grid_alpha.CopyStructure(grid)
        self.grid_alpha.GetPointData().SetScalars(self.vtk_array)
        self.engine = None
        self.applied = None

    @staticmethod
    def _as_flat(source):
        """VTK 点序是 x 最快，三维缓冲必须按 Fortran 序展开；一维输入原样通过。"""
        values = np.asarray(source)
        return values.ravel(order="F") if values.ndim > 1 else values

    @property
    def enabled(self):
        return self.engine is not None

    @property
    def energy_count(self) -> int:
        """缓冲对应的能量轴长度（能量索引是慢轴）。"""
        return int(self.buffer.shape[0]) // self._plane

    def attach(self):
        """让 mapper 使用二分量网格，并关闭 IndependentComponents。"""
        self.volume.mapper.dataset = self.grid_alpha
        self.volume.GetProperty().SetIndependentComponents(False)
        self.volume.mapper.Modified()
        self.engine = True
        self.applied = None

    def detach(self):
        if self.engine is None:
            return
        self.volume.mapper.dataset = self.grid
        self.volume.GetProperty().SetIndependentComponents(True)
        self.volume.mapper.Modified()
        self.engine = None
        self.applied = None

    def refresh_intensity(self, source, finite_flat=None):
        """数据更新后重写第一分量与缺失掩膜；原始强度始终逐位复制，不参与计算。"""
        self.buffer[:, 0] = self._as_flat(source)
        self.finite_flat = finite_flat
        self.vtk_array.Modified()
        self.applied = None

    ALPHA_CHUNK_VOXELS = 2_000_000

    def apply(self, multiplier, opac_mode, level_info, state_prefix):
        """写入最终 alpha：alpha = clip(alpha_base(I) * m(E), 0, 1)。

        缓冲区按 x 最快展开，因此可视图为 (E, kx*ky, component)：能量索引是慢
        轴，倍率沿慢轴广播，逐体素只算一次一维查表。np.interp 没有 out 参数，
        按能量分块计算，把临时数组限制在块大小内。
        """
        if (
            self.applied is not None
            and self.applied[0] == state_prefix
            and np.array_equal(self.applied[1], multiplier)
        ):
            return
        values = np.asarray(multiplier, dtype=np.float64).reshape(-1)
        energy_count = int(self.buffer.shape[0]) // self._plane
        if values.size != energy_count:
            # 长度不符必须显式失败：广播会把过长的倍率静默截断，画出一张看起来
            # 正常、实际错位的图。
            raise ValueError(
                f"Opacity multiplier length {values.size} does not match the "
                f"volume energy axis {energy_count}."
            )
        self.attach()
        view = self.buffer.reshape(energy_count, self._plane, 2)
        gain = values[:, None]
        finite = (
            self.finite_flat.reshape(energy_count, self._plane)
            if self.finite_flat is not None
            else None
        )
        chunk = max(1, self.ALPHA_CHUNK_VOXELS // max(self._plane, 1))
        for start in range(0, energy_count, chunk):
            stop = min(energy_count, start + chunk)
            alpha = display_transfer.opacity_values(
                view[start:stop, :, 0].reshape(-1), level_info, opac_mode
            )
            alpha *= np.broadcast_to(gain[start:stop], (stop - start, self._plane)).reshape(-1)
            np.clip(alpha, 0.0, 1.0, out=alpha)
            block = alpha.reshape(stop - start, self._plane)
            if finite is not None:
                block[~finite[start:stop]] = 0.0
            view[start:stop, :, 1] = block
        self.vtk_array.Modified()
        self.volume.mapper.Modified()
        self.applied = (state_prefix, values)


class VolumeReveal:
    """逐体素揭示：按到达时间把基线不透明度逐段写进体渲染的第二分量。

    揭示期间画面始终由同一个体渲染 actor、同一套颜色传递函数绘制，变化的只有
    第二分量里的 alpha：``alpha = alpha_base × smoothstep((p − arrival) / width)``。
    入场开始时第二分量全部写 0（真实体素完全不可见），每帧只改写本帧进入淡入带
    的体素，结束时恢复基线并把通道还原成入场前的样子。

    通道是揭示自己新建的 :class:`VolumeAlphaChannel`，不借用体渲染会话的通道：
    入场期间会话照常重绘（改色阶、开关平带插件）只会写它自己的缓冲，不会把还没
    点亮的体素一次性写亮。
    """

    def __init__(self, session, *, width: float):
        self.session = session
        self.width = float(width)
        self._volume = session.volume
        self._grid = session.grid
        self._channel = None
        self._order = None
        self._arrival = None
        self._base = None
        self._full = None
        self._cursor = None
        #: 带掩码揭示时一开始不可见的体素（VTK 点序平铺下标）；None 表示整块都不可见。
        self._hidden = None
        self._progress = 0.0
        self._style_key = None
        self._active = False
        #: 进度是否已经到 1（完整基线已经写回第二分量）。
        self._complete = False
        #: 显示映射滑移（上一页 → 新页的逐体素显示数组插值）；不启用时为 None。
        self._morph = None

    # ------------------------------------------------------------------ 生命周期
    def begin(self, hidden=None) -> np.ndarray:
        """挂上二分量通道，返回基线不透明度（VTK 点序的平铺数组）。

        ``hidden`` 为 None 时第二分量全部清零（入场：整块体素都等粒子落位才点亮）；
        给出 VTK 点序的平铺下标时只把这些体素清零，其余保持基线（吸回：只有新出现
        的体素等粒子落位才点亮）。
        """
        session = self.session
        self._channel = VolumeAlphaChannel(
            session.volume, session.grid, session.host_buffer, session.finite_flat
        )
        self._channel.attach()
        self._write_baseline()
        baseline = self._channel.buffer[:, 1].copy()
        # 完整基线留一份：进度 1 时整条写回，最后一帧就等于正常画面（见 advance）。
        self._full = baseline
        self._hidden = self._normalized_hidden(hidden)
        if self._hidden is None:
            self._channel.buffer[:, 1] = 0.0
        else:
            self._channel.buffer[self._hidden, 1] = 0.0
        self._touch()
        self._assert_wiring()
        self._style_key = self._session_key()
        self._active = True
        session._reveal = self
        return baseline

    def bind(self, order, arrival, baseline) -> None:
        """绑定到达场：排序后的体素下标、到达时间，以及这些体素的基线不透明度。"""
        self._order = np.ascontiguousarray(np.asarray(order, dtype=np.int64).reshape(-1))
        self._arrival = np.ascontiguousarray(
            np.asarray(arrival, dtype=np.float32).reshape(-1)
        )
        base = np.asarray(baseline, dtype=np.float32).reshape(-1)
        self._full = np.ascontiguousarray(base)
        self._base = np.ascontiguousarray(base[self._order])
        self._cursor = RevealCursor(self._arrival)
        if self._morph is not None:
            self._reset_morph_gate()

    def advance(self, progress: float) -> None:
        """把进度推进到 ``progress``：只改写本帧进入淡入带的体素。

        启用映射滑移时整块缓冲按「上一页 → 新页」插值重写，隐藏子集再按门控单独写；
        退场方向没有到达场，滑移照常推进。
        """
        if not self._active:
            return
        if self._morph is None and self._cursor is None:
            return
        value = float(min(1.0, max(self._progress, float(progress))))
        if self._morph is not None:
            self._write_morph(value)
        else:
            start, stop = self._cursor.advance(value, self.width)
            if stop > start:
                factor = reveal_factor(value, self._arrival[start:stop], self.width)
                self._channel.buffer[self._order[start:stop], 1] = self._base[start:stop] * factor
                self._touch()
        self._progress = value
        if value >= 1.0 and not self._complete:
            # 进度 1：把完整基线写回第二分量。参与揭示的体素此时已经等于基线，但
            # 基线不透明度低于可见阈值、没参与揭示的体素一直是 0；不写回的话，
            # 最后一帧会比正常画面少一层由这些低不透明度体素累积出来的薄雾。
            self._complete = True
            if self._morph is not None:
                # 滑移的终点：两个分量都等于新页的显示数组。
                np.copyto(self._channel.buffer, self._morph["incoming"])
                self._touch()
            elif self._full is not None and self._full.size == self._channel.buffer.shape[0]:
                self._channel.buffer[:, 1] = self._full
                self._touch()
            else:
                self._write_baseline()

    # ------------------------------------------------------------------ 映射滑移
    def set_morph(self, outgoing, incoming, *, window=(0.0, 1.0), outgoing_level_info=None,
                  incoming_level_info=None, cmap=None) -> bool:
        """启用显示映射滑移：逐帧把缓冲从上一页的显示数组插值到新页的显示数组。

        两份数组都是 VTK 点序的 ``(N, 2)``（颜色坐标 + 最终 alpha）。进度 0 严格等于
        ``outgoing``，进度 1 严格等于 ``incoming``；隐藏子集的 alpha 再乘到达门控，
        尚未到达的体素始终为 0。形状对不上或含非有限值时返回 False（不启用）。
        """
        if not self._active or self._channel is None:
            return False
        size = int(self._channel.buffer.shape[0])
        try:
            source = np.ascontiguousarray(outgoing, dtype=np.float32).reshape(-1, 2)
            target = np.ascontiguousarray(incoming, dtype=np.float32).reshape(-1, 2)
        except (TypeError, ValueError):
            return False
        if source.shape[0] != size or target.shape[0] != size:
            return False
        if not (np.all(np.isfinite(source)) and np.all(np.isfinite(target))):
            return False
        self._morph = {
            "outgoing": source,
            "incoming": target,
            "window": (float(window[0]), float(window[1])),
            "gate": None,
            "blend": 0.0,
            "outgoing_level_info": dict(outgoing_level_info or {}),
            "incoming_level_info": dict(incoming_level_info or {}),
            "cmap": None if cmap is None else str(cmap),
        }
        self._reset_morph_gate()
        self._install_display_transfer()
        self._write_morph(self._progress)
        return True

    def _reset_morph_gate(self) -> None:
        """整块门控数组：非隐藏体素为 1，隐藏子集从 0 起按到达时间淡入。

        门控按体素下标整块存放，每帧只把本帧进入淡入带的体素写进去，再对第二分量做
        一次整块乘法。逐帧对隐藏子集做 gather / scatter 在 450 万体素上要 60 ms 左右，
        整块乘法只要 3 ms。
        """
        morph = self._morph
        if morph is None or self._channel is None:
            return
        order = self._order
        if order is None or not order.size:
            morph["gate"] = None
            return
        gate = np.ones(int(self._channel.buffer.shape[0]), dtype=np.float32)
        gate[order] = 0.0
        morph["gate"] = gate

    @property
    def morph_active(self) -> bool:
        """是否启用了显示映射滑移。"""
        return self._morph is not None

    def morph_blend(self) -> float:
        """当前滑移因子（0 = 上一页的画面，1 = 新页的画面）。"""
        return 0.0 if self._morph is None else float(self._morph["blend"])

    def _write_morph(self, value: float) -> None:
        """按进度 ``value`` 重写整块缓冲：``outgoing + (incoming - outgoing) * g``。"""
        morph = self._morph
        buffer = self._channel.buffer
        factor = glide_factor(value, morph["window"])
        morph["blend"] = factor
        # 三次原地整块运算直接落在通道缓冲上，不再额外留一份临时数组。
        np.subtract(morph["incoming"], morph["outgoing"], out=buffer)
        np.multiply(buffer, np.float32(factor), out=buffer)
        np.add(buffer, morph["outgoing"], out=buffer)
        gate = morph["gate"]
        order = self._order
        if gate is not None and order is not None and order.size:
            if gate.size != int(buffer.shape[0]):
                self._reset_morph_gate()
                gate = morph["gate"]
            start, stop = self._cursor.advance(value, self.width)
            if stop > start:
                gate[order[start:stop]] = reveal_factor(value, self._arrival[start:stop], self.width)
            # 隐藏子集：整块乘上门控，尚未到达的体素严格为 0。
            np.multiply(buffer[:, 1], gate, out=buffer[:, 1])
        self._touch()
        self._update_morph_colorbar(factor)

    def _install_display_transfer(self) -> None:
        """滑移期间把 mapper 切到显示空间：``[0, 1]`` 上的纯调色板 + 恒等不透明度。

        component 0 已经是颜色坐标（带过 Gamma 与色带区间），不能再按强度范围查一次表。
        """
        morph = self._morph or {}
        style = getattr(self.session, "_last_style", None)
        cmap = morph.get("cmap") or (style[2] if style else "magma")
        palette = colormaps.get_cmap(cmap)
        samples = np.linspace(0.0, 1.0, 256)
        colors = palette(samples, bytes=True).astype(np.float64) / 255.0
        function = vtk.vtkColorTransferFunction()
        for position, rgba in zip(samples, colors):
            function.AddRGBPoint(float(position), float(rgba[0]), float(rgba[1]), float(rgba[2]))
        prop = self._volume.GetProperty()
        try:
            # 查色表操作会重建体属性的不透明度折线，必须放在设恒等映射之前。
            self._volume.mapper.lookup_table.apply_cmap(palette, n_values=256)
            self._volume.mapper.scalar_range = (0.0, 1.0)
            self._volume.mapper.lookup_table.scalar_range = (0.0, 1.0)
        except Exception:
            pass
        prop.SetColor(function)
        prop.SetScalarOpacity(identity_opacity_function())
        prop.SetIndependentComponents(False)

    def _update_morph_colorbar(self, factor: float) -> None:
        """色带刻度跟着滑移走：黑 / 灰 / 白强度值按因子插值。"""
        morph = self._morph or {}
        source = morph.get("outgoing_level_info") or {}
        target = morph.get("incoming_level_info") or {}
        if not source or not target:
            return
        info = dict(target)
        for key in ("black_value", "gray_value", "white_value", "data_min", "data_max"):
            if key in source and key in target:
                info[key] = float(source[key]) + (float(target[key]) - float(source[key])) * float(factor)
        cmap = morph.get("cmap") or "magma"
        try:
            plotter = self.session.plotter
            scalar_bar = plotter.scalar_bars[VisualEngine.COLORBAR_TITLE]
            scalar_bar.SetLookupTable(VisualEngine._3d_colorbar_lut(cmap, info))
            VisualEngine._apply_3d_colorbar_ticks(plotter, info, normalized=True)
        except Exception:
            pass

    def _rebase_morph(self) -> None:
        """会话基线在滑移期间变了：以当前画面为新起点，重新取新页显示数组并继续滑移。"""
        morph = self._morph
        try:
            incoming = self.session.export_display_arrays()
        except Exception:
            incoming = None
        if incoming is None:
            return
        target = np.ascontiguousarray(incoming, dtype=np.float32).reshape(-1, 2)
        if target.shape[0] != self._channel.buffer.shape[0]:
            return
        # 新起点是「未乘门控的当前画面」：隐藏子集随后再乘一次门控，画面保持连续。
        source = morph["outgoing"]
        blend = np.float32(morph["blend"])
        morph["outgoing"] = np.ascontiguousarray(
            source + (morph["incoming"] - source) * blend, dtype=np.float32
        )
        morph["incoming"] = target
        now = float(self._progress)
        _low, high = morph["window"]
        morph["window"] = (now, high if now < high else 1.0)
        morph["incoming_level_info"] = dict(getattr(self.session, "level_info", None) or {})
        self._install_display_transfer()
        self._write_morph(now)

    def finish(self) -> None:
        """恢复基线并把通道还原成入场前的样子；场景已重建时什么都不做。"""
        session = self.session
        try:
            if not self._active:
                return
            if session.volume is self._volume and session.grid is self._grid:
                self._channel.detach()
                if session.display_channel is not None:
                    session.display_channel.attach()
                    self._volume.GetProperty().SetScalarOpacity(identity_opacity_function())
                else:
                    if session.alpha_channel is not None:
                        session.alpha_channel.attach()
                    session.restore_style()
                # 体渲染 mapper 只在输入比上次构建新时才重传体素纹理；会话自己的通道
                # 比揭示通道旧，不显式标记就会一直画揭示通道留在显卡上的那一帧。
                restored = session.display_channel or session.alpha_channel
                if restored is not None:
                    restored.vtk_array.Modified()
                    restored.grid_alpha.Modified()
                else:
                    self._grid.Modified()
                self._volume.mapper.Modified()
        finally:
            self._active = False
            if getattr(session, "_reveal", None) is self:
                session._reveal = None
            self._morph = None
            self._channel = None
            self._order = None
            self._arrival = None
            self._base = None
            self._full = None
            self._hidden = None
            self._cursor = None

    # ------------------------------------------------------------------ 状态
    @property
    def active(self) -> bool:
        return bool(self._active)

    @property
    def visible_count(self) -> int:
        """参与揭示的体素数（基线不透明度高于可见阈值的体素）。"""
        return 0 if self._order is None else int(self._order.size)

    @property
    def revealed_fraction(self) -> float:
        """已完全点亮的体素比例。"""
        if self._order is None or self._order.size == 0:
            return 0.0
        return float(self._cursor.position) / float(self._order.size)

    def alpha(self) -> np.ndarray:
        """当前第二分量（逐体素不透明度）的副本；测试与验收用它核对揭示。"""
        if self._channel is None:
            return np.zeros(0, dtype=np.float32)
        return np.array(self._channel.buffer[:, 1], dtype=np.float32, copy=True)

    # ------------------------------------------------------------------ 内部
    def _write_baseline(self) -> None:
        """按体渲染会话当前的状态，把基线（颜色分量 + 不透明度）写进揭示通道。"""
        session = self.session
        channel = self._channel
        source = session.display_channel
        if source is None:
            source = session.alpha_channel
        if source is not None:
            # 局部增强或平带插件路径：基线取会话通道里已经算好的结果，揭示只做乘法。
            np.copyto(channel.buffer, source.buffer)
        else:
            # applied 缓存必须清掉：上一次基线可能来自会话通道（带倍率），现在
            # 会话已经没有通道了，沿用缓存会把旧倍率留在揭示里。
            channel.applied = None
            channel.apply(
                np.ones(channel.energy_count, dtype=np.float32),
                session.opac_mode,
                session.level_info,
                ("volume-reveal",),
            )
        self._touch()

    def _normalized_hidden(self, hidden):
        """把调用方给的隐藏下标整理成 VTK 点序的平铺下标（去重、排序、丢掉越界）；None 原样返回。"""
        if hidden is None:
            return None
        index = np.asarray(hidden)
        if index.dtype == bool:
            index = np.flatnonzero(index.reshape(-1))
        index = np.asarray(index, dtype=np.int64).reshape(-1)
        size = int(self._channel.buffer.shape[0])
        return np.ascontiguousarray(np.unique(index[(index >= 0) & (index < size)]))

    def _write_current(self) -> None:
        """按当前进度重写全部参与揭示的体素；会话换基线之后用。"""
        buffer = self._channel.buffer
        if self._hidden is None:
            buffer[:, 1] = 0.0
        else:
            # 带掩码：未隐藏的体素保持基线，隐藏子集从 0 起按到达场点亮。
            buffer[:, 1] = self._full
            buffer[self._hidden, 1] = 0.0
        if self._order is not None and self._order.size:
            factor = reveal_factor(self._progress, self._arrival, self.width)
            buffer[self._order, 1] = self._base * factor.astype(np.float32)
        self._touch()

    def _assert_wiring(self) -> None:
        """守住二分量接线：会话重绘会按自己的路径重设不透明度传递函数。"""
        prop = self._volume.GetProperty()
        prop.SetIndependentComponents(False)
        prop.SetScalarOpacity(identity_opacity_function())
        self._volume.mapper.dataset = self._channel.grid_alpha
        if self._morph is not None:
            self._install_display_transfer()
        self._volume.mapper.Modified()

    def _touch(self) -> None:
        self._channel.vtk_array.Modified()
        self._volume.mapper.Modified()

    def _session_key(self) -> str:
        """会话里会影响基线的状态；变了就要按新基线重写当前揭示。"""
        session = self.session
        level = session.level_info or {}
        numbers = tuple(
            sorted(
                (str(key), float(value))
                for key, value in level.items()
                if isinstance(value, (int, float, np.number))
            )
        )
        multiplier = session.opacity_multiplier
        return repr(
            (
                str(session.opac_mode),
                numbers,
                None if multiplier is None else tuple(float(value) for value in multiplier),
                id(session.alpha_channel),
                id(session.display_channel),
                getattr(session, "_display_signature", None),
            )
        )

    def after_render(self) -> None:
        """体渲染会话重绘之后调用：守住接线；会话状态变了就按新基线重写。"""
        session = self.session
        if (
            not self._active
            or session.volume is not self._volume
            or session.grid is not self._grid
        ):
            return
        key = self._session_key()
        if key != self._style_key:
            self._style_key = key
            self._refresh_baseline()
        self._assert_wiring()

    def _refresh_baseline(self) -> None:
        """会话状态变了：按新基线重写当前揭示。

        到达场不变（它只取决于粒子落位），只把已绑定体素的基线换成新的；绑定
        之后才变得可见的体素仍然不可见，结束时随通道一起恢复。
        """
        if self._channel is None:
            return
        if self._morph is not None:
            self._rebase_morph()
            return
        self._write_baseline()
        self._full = self._channel.buffer[:, 1].copy()
        if self._order is None:
            if self._hidden is None:
                self._channel.buffer[:, 1] = 0.0
            else:
                self._channel.buffer[self._hidden, 1] = 0.0
            self._touch()
            return
        self._base = np.ascontiguousarray(self._channel.buffer[self._order, 1])
        if self._complete:
            # 进度已经到 1：完整基线就是最终画面，不再按到达场重写。
            self._touch()
            return
        self._write_current()

def configure_volume_quality(volume, plotter, quality="exact", quality_config=None, *, publication=False):
    config = resolved_render_quality(quality_config)
    mapper = volume.mapper
    interactive = str(getattr(quality, "value", quality)).lower() == "preview"
    interpolation = (vtk.VTK_LINEAR_INTERPOLATION if config["interpolation"] == "linear"
                     else vtk.VTK_NEAREST_INTERPOLATION)
    if hasattr(mapper, "SetInterpolationMode"):
        mapper.SetInterpolationMode(interpolation)
    else:
        volume.GetProperty().SetInterpolationType(interpolation)
    explicit = config["mode"] == "explicit"
    mapper.SetAutoAdjustSampleDistances(not explicit)
    if hasattr(mapper, "SetInteractiveAdjustSampleDistances"):
        mapper.SetInteractiveAdjustSampleDistances(not explicit)
    if explicit:
        if publication:
            if "jittering" in config:
                factor = 0.25 if config["resting"] == "fine" else 0.5
            else:
                factor = 0.25
        elif interactive:
            factor = 2.0
        else:
            factor = 0.25 if config["resting"] == "fine" else 0.5
        spacing = tuple(float(value) for value in mapper.dataset.spacing)
        mapper.SetSampleDistance(display_transfer.display_unit_distance(spacing) * factor)
    if hasattr(mapper, "SetUseJittering"):
        mapper.SetUseJittering(bool(config.get("jittering", False)))
    interactor = getattr(plotter, "iren", None)
    native = getattr(interactor, "interactor", interactor)
    if native is not None:
        native.SetDesiredUpdateRate(15.0 if interactive else 2.0)
        native.SetStillUpdateRate(2.0)


class VisualEngine:
    """渲染与绘图引擎，负责所有 3D 和 2D 的视觉呈现"""

    COLORBAR_TITLE = "Intensity"
    #: 数值色条上显示的物理量；数据源声明了量名与单位时由主窗口改写。
    COLORBAR_LABEL = "Intensity"

    # 色带锁定状态。_last_data_range 记录最近一次渲染实际使用的数据范围
    # (data_min, data_max)；_locked_data_range 非空时，_level_info 不再按
    # 当前帧数据重新归一化，而是沿用锁定时刻捕获的范围分配颜色。
    _last_data_range = None
    _locked_data_range = None

    @classmethod
    def lock_data_range(cls):
        """按当前色带冻结数据范围；返回是否捕获到已渲染数据的范围。"""
        if cls._last_data_range is None:
            return False
        cls._locked_data_range = (
            float(cls._last_data_range[0]),
            float(cls._last_data_range[1]),
        )
        return True

    @classmethod
    def unlock_data_range(cls):
        """解除色带锁定，恢复按每帧数据自动归一化。"""
        cls._locked_data_range = None

    @classmethod
    def locked_data_range(cls):
        """当前锁定的数据范围；未锁定时为 None。"""
        return cls._locked_data_range

    @staticmethod
    def _level_info(data, levels_params, include_zero=False):
        black, gamma, white = levels_params
        locked = VisualEngine._locked_data_range
        if locked is not None:
            d_min, d_max = float(locked[0]), float(locked[1])
        else:
            source = np.asarray(data)
            if source.size == 0:
                d_min, d_max = 0.0, 1.0
            else:
                try:
                    d_min, d_max = float(np.nanmin(source)), float(np.nanmax(source))
                except (TypeError, ValueError):
                    d_min, d_max = 0.0, 1.0
                if not np.isfinite(d_min) or not np.isfinite(d_max):
                    finite = source[np.isfinite(source)]
                    if finite.size == 0:
                        d_min, d_max = 0.0, 1.0
                    else:
                        d_min, d_max = float(np.min(finite)), float(np.max(finite))
            if include_zero:
                d_min = min(d_min, 0.0)
                d_max = max(d_max, 0.0)
            VisualEngine._last_data_range = (d_min, d_max)

        return display_transfer.level_info((d_min, d_max), levels_params)

    @staticmethod
    def _level_mapped_positions(level_info, samples):
        return display_transfer.mapped_positions(level_info, samples)

    @staticmethod
    def _leveled_cmap(cmap, level_info):
        base_cmap = colormaps.get_cmap(cmap) if isinstance(cmap, str) else cmap
        return LeveledColormap(base_cmap, level_info)

    @staticmethod
    def _mapped_opacity(opacity, level_info):
        return display_transfer.mapped_opacity(opacity, level_info)

    @staticmethod
    def _level_ticks(level_info):
        ticks = [
            float(level_info["black_value"]),
            float(level_info["gray_value"]),
            float(level_info["white_value"]),
        ]
        deduped = []
        for tick in ticks:
            if not deduped or not np.isclose(tick, deduped[-1], rtol=1e-9, atol=1e-12):
                deduped.append(tick)
        return deduped

    @staticmethod
    def _format_level_tick(value):
        return f"{float(value):.4g}"

    @staticmethod
    def _plotter_text_color(plotter):
        try:
            bg = plotter.background_color
            return "black" if bg[0] > 0.9 and bg[1] > 0.9 and bg[2] > 0.9 else "white"
        except Exception:
            return "white"

    @staticmethod
    def _remove_3d_colorbar(plotter):
        try:
            plotter.remove_scalar_bar(VisualEngine.COLORBAR_TITLE, render=False)
        except Exception:
            pass

    @staticmethod
    def clear_3d_colorbar(plotter):
        VisualEngine._remove_3d_colorbar(plotter)

    @staticmethod
    def volume_viewport_layout(width, height, *, long_title=False):
        """Screen-space scale, tick density and legend orientation in VTK pixels."""
        if width <= 0 or height <= 0:
            return 1.0, 5, False
        short = min(width, height)
        labels = 2 if short < 240 else 3 if short < 420 else 5
        # A fitted cube occupies about 80% of the camera's vertical span.
        # Reserve a fixed text margin where possible. Preserve at least half
        # the short dimension for data in very small cells.
        # VTK rotates an axis title around the middle of its projected edge.
        # On a thin volume, a title with units can extend below both endpoints.
        margin = min(86 if long_title and width < 520 else 66, short * .25)
        scale = min(1.0, (short - 2 * margin) / (.8 * height))
        return scale, labels, width < 520

    @staticmethod
    def layout_volume_legend(plotter, horizontal, *, inset=False):
        """Use the lower edge when there is no room for labels on the right."""
        try:
            bar = plotter.scalar_bars[VisualEngine.COLORBAR_TITLE]
        except (KeyError, AttributeError):
            return
        if horizontal:
            bar.SetOrientationToHorizontal()
            # Leave the lower left free for the sloping Y title. Keep the bar
            # and both endpoint labels inside the right edge.
            bar.SetPosition(.36 if inset else .15, .025)
            bar.SetWidth(.54 if inset else .70)
            bar.SetHeight(.085)
        else:
            bar.SetOrientationToVertical()
            bar.SetPosition(.88, .08)
            bar.SetWidth(.08)
            bar.SetHeight(.84)
        # VTK places annotations on the opposite side from tick labels.
        # Keep the visible set on the inside of a compact horizontal bar.
        if horizontal and bar.GetDrawAnnotations():
            bar.SetTextPositionToPrecedeScalarBar()
        else:
            bar.SetTextPositionToSucceedScalarBar()
        return bar

    @staticmethod
    def _3d_colorbar_args(plotter):
        return {
            "title": VisualEngine.COLORBAR_TITLE,
            "vertical": True,
            "position_x": 0.88,
            "position_y": 0.08,
            "width": 0.08,
            "height": 0.84,
            "n_labels": 3,
            "fmt": "%.4g",
            "color": VisualEngine._plotter_text_color(plotter),
            "title_font_size": 12,
            "label_font_size": 10,
            "use_opacity": False,
        }

    @staticmethod
    def _apply_3d_colorbar_ticks(plotter, level_info, *, normalized=False):
        try:
            scalar_bar = plotter.scalar_bars[VisualEngine.COLORBAR_TITLE]
            scalar_bar.SetTitle("" if VisualEngine.COLORBAR_LABEL == VisualEngine.COLORBAR_TITLE
                                else VisualEngine.COLORBAR_LABEL)
            scalar_bar.SetDrawTickLabels(not normalized)
            scalar_bar.SetDrawAnnotations(normalized)
            if normalized:
                return
            labels = vtk.vtkDoubleArray()
            for tick in VisualEngine._level_ticks(level_info):
                labels.InsertNextValue(float(tick))
            scalar_bar.SetCustomLabels(labels)
            scalar_bar.SetUseCustomLabels(True)
            scalar_bar.SetNumberOfLabels(labels.GetNumberOfValues())
            scalar_bar.SetLabelFormat("%.4g")
        except Exception:
            pass

    @staticmethod
    def _3d_colorbar_lut(cmap, level_info):
        """Use color coordinates for geometry and label physical intensities."""
        palette = colormaps.get_cmap(cmap) if isinstance(cmap, str) else cmap
        palette = LeveledColormap(palette, dict(level_info, gamma_power=1.0))
        lut = pv.LookupTable(cmap=palette, scalar_range=(0., 1.))
        lut.annotations = {position: VisualEngine._format_level_tick(level_info[key])
                           for position, key in ((0., "black_value"), (.5, "gray_value"), (1., "white_value"))}
        return lut

    @staticmethod
    def _colorbar_mappable(cmap, level_info):
        """Show the selected palette interval with ticks positioned by Gamma."""
        palette = cmap.base_cmap if isinstance(cmap, LeveledColormap) else cmap
        palette = LeveledColormap(palette, dict(level_info, gamma_power=1.0))
        return ScalarMappable(norm=PowerNorm(level_info["gamma_power"],
                                            vmin=level_info["black_value"], vmax=level_info["white_value"]),
                              cmap=palette)

    @staticmethod
    def clear_2d_colorbar(ax):
        ax._arpes_image = None
        ax._arpes_render_signature = None
        ax._arpes_preview_background = None
        ax._arpes_preview_background_signature = None
        # 等比显示属于 2D 图像自身的状态：图像撤销后必须恢复自由比例，否则
        # 1D 曲线和空态画幅会继续被锁成方形。
        try:
            ax.set_aspect("auto")
        except Exception:
            pass
        colorbar = getattr(ax, "_arpes_colorbar", None)
        if colorbar is not None:
            try:
                colorbar.remove()
            except Exception:
                pass
            ax._arpes_colorbar = None
        ax._arpes_colorbar_ax = None

        fig = getattr(ax, "figure", None)
        if fig is None:
            return

        for extra_ax in list(fig.axes) + list(getattr(ax, "child_axes", ())):
            if extra_ax is not ax and getattr(extra_ax, "_arpes_colorbar_axis", False):
                try:
                    extra_ax.remove()
                except Exception:
                    pass

        base_position = getattr(ax, "_arpes_base_position", None)
        if base_position is not None:
            try:
                ax.set_position(base_position)
            except Exception:
                pass

    # 色条是图像主轴的子坐标系（比例相对图像宽度）。等比显示时 matplotlib 会
    # 把图像收进画幅并在两侧留白，子坐标系会跟着图像一起收缩，因此色条始终紧贴
    # 图像右缘、与图像等高，窗口缩放时不需要任何重新布局。
    COLORBAR_INSET_PAD = 0.020
    COLORBAR_INSET_WIDTH = 0.050

    @staticmethod
    def _2d_image_position(ax):
        """2D 图像主轴的位置（图幅比例），右侧预留出色条所在的空间。"""
        fig = getattr(ax, "figure", None)
        base_position = getattr(ax, "_arpes_base_position", None)
        if base_position is None:
            try:
                base_position = ax.get_subplotspec().get_position(fig).frozen()
            except Exception:
                base_position = ax.get_position().frozen()
            ax._arpes_base_position = base_position

        pad = max(0.010, min(0.025, base_position.width * 0.025))
        colorbar_width = max(0.018, min(0.035, base_position.width * 0.045))
        main_width = max(0.10, base_position.width - pad - colorbar_width)

        return [base_position.x0, base_position.y0, main_width, base_position.height]

    @staticmethod
    def _add_2d_colorbar(ax, image, level_info):
        fig = getattr(ax, "figure", None)
        if fig is None:
            return

        VisualEngine.clear_2d_colorbar(ax)
        ax.set_position(VisualEngine._2d_image_position(ax))

        colorbar_ax = ax.inset_axes(
            [
                1.0 + VisualEngine.COLORBAR_INSET_PAD,
                0.0,
                VisualEngine.COLORBAR_INSET_WIDTH,
                1.0,
            ]
        )
        colorbar_ax._arpes_colorbar_axis = True
        # 右键菜单据此把这条色带解析为背景目标。
        colorbar_ax._arpes_band_target = ("background", None)
        colorbar = fig.colorbar(VisualEngine._colorbar_mappable(image.cmap, level_info), cax=colorbar_ax)
        VisualEngine._configure_2d_colorbar(colorbar, level_info)
        ax._arpes_colorbar = colorbar
        ax._arpes_colorbar_ax = colorbar_ax

    @staticmethod
    def _configure_2d_colorbar(colorbar, level_info):
        ticks = VisualEngine._level_ticks(level_info)
        colorbar.set_ticks(ticks)
        colorbar.set_ticklabels([VisualEngine._format_level_tick(tick) for tick in ticks])
        colorbar.set_label(VisualEngine.COLORBAR_LABEL, color=theme.TEXT_1)
        colorbar.ax.tick_params(colors=theme.TEXT_2)
        colorbar.ax.yaxis.label.set_color(theme.TEXT_1)
        for tick_label in colorbar.ax.get_yticklabels():
            tick_label.set_color(theme.TEXT_2)
        try:
            colorbar.outline.set_edgecolor(theme.BORDER_HEX)
        except Exception:
            pass

    @staticmethod
    def apply_2d_theme(ax, canvas, *, line_colors=None, colorbars=()):
        ax._arpes_preview_background = None
        ax._arpes_preview_background_signature = None
        fig = ax.figure
        fig.set_facecolor(theme.CANVAS_BG)
        theme_colorbars = tuple(
            colorbar
            for colorbar in (getattr(ax, "_arpes_colorbar", None), *colorbars)
            if colorbar is not None and getattr(colorbar, "ax", None) is not None
        )
        plot_axes = list(fig.axes)
        for colorbar in theme_colorbars:
            if colorbar.ax not in plot_axes:
                plot_axes.append(colorbar.ax)
        text_colors = {
            to_rgba(palette[key]): key
            for key in ("TEXT_1", "TEXT_2", "TEXT_3")
            for palette in theme.PALETTES.values()
        }
        for current_ax in plot_axes:
            current_ax.set_facecolor(theme.CANVAS_BG)
            for spine in current_ax.spines.values():
                spine.set_color(theme.BORDER_HEX)
            current_ax.title.set_color(theme.TEXT_1)
            current_ax.xaxis.label.set_color(theme.TEXT_1)
            current_ax.yaxis.label.set_color(theme.TEXT_1)
            current_ax.tick_params(colors=theme.TEXT_2)
            for axis in (current_ax.xaxis, current_ax.yaxis):
                for gridline in axis.get_gridlines():
                    gridline.set_color(theme.BORDER_HEX)
            for text in current_ax.texts:
                try:
                    key = text_colors.get(to_rgba(text.get_color()))
                except (TypeError, ValueError):
                    key = None
                if key:
                    text.set_color(getattr(theme, key))
        for text in fig.texts:
            try:
                key = text_colors.get(to_rgba(text.get_color()))
            except (TypeError, ValueError):
                key = None
            if key:
                text.set_color(getattr(theme, key))
        if line_colors is not None:
            for line, color in zip(ax.lines, line_colors):
                line.set_color(color)
        legend = ax.get_legend()
        if legend is not None:
            legend.get_frame().set_facecolor(theme.BG_3)
            legend.get_frame().set_edgecolor(theme.BORDER_HEX)
            for text in legend.get_texts():
                text.set_color(theme.TEXT_1)
        for colorbar in theme_colorbars:
            try:
                colorbar.outline.set_edgecolor(theme.BORDER_HEX)
            except (AttributeError, RuntimeError):
                pass
        canvas.draw_idle()

    @staticmethod
    def apply_3d_text_theme(plotter):
        try:
            color = to_rgba(VisualEngine._plotter_text_color(plotter))[:3]
            for scalar_bar in plotter.scalar_bars.values():
                for name in (
                    "GetTitleTextProperty",
                    "GetLabelTextProperty",
                    "GetAnnotationTextProperty",
                ):
                    getter = getattr(scalar_bar, name, None)
                    if getter is not None:
                        getter().SetColor(*color)
        except (AttributeError, RuntimeError, TypeError, KeyError):
            pass

    @staticmethod
    def _update_2d_colorbar(ax, image, level_info):
        colorbar = getattr(ax, "_arpes_colorbar", None)
        if colorbar is None or getattr(colorbar, "ax", None) is None:
            VisualEngine._add_2d_colorbar(ax, image, level_info)
            return
        try:
            colorbar.update_normal(VisualEngine._colorbar_mappable(image.cmap, level_info))
            VisualEngine._configure_2d_colorbar(colorbar, level_info)
        except Exception:
            VisualEngine._add_2d_colorbar(ax, image, level_info)

    @staticmethod
    def _supports_2d_blit(canvas):
        return bool(
            getattr(canvas, "supports_blit", False)
            and hasattr(canvas, "copy_from_bbox")
            and hasattr(canvas, "restore_region")
            and hasattr(canvas, "blit")
        )

    @staticmethod
    def _ensure_2d_preview_cache(ax, canvas):
        """Keep an axes background for image-only PREVIEW redraws."""
        if getattr(ax, "_arpes_preview_canvas", None) is canvas:
            return

        ax._arpes_preview_canvas = canvas
        ax._arpes_preview_background = None
        ax._arpes_preview_background_signature = None

        def cache_background(_event):
            if not VisualEngine._supports_2d_blit(canvas):
                ax._arpes_preview_background = None
                ax._arpes_preview_background_signature = None
                return
            try:
                ax._arpes_preview_background = canvas.copy_from_bbox(ax.bbox)
                ax._arpes_preview_background_signature = getattr(
                    ax, "_arpes_render_signature", None
                )
            except (AttributeError, RuntimeError):
                ax._arpes_preview_background = None
                ax._arpes_preview_background_signature = None

        def invalidate_background(_event):
            ax._arpes_preview_background = None
            ax._arpes_preview_background_signature = None

        try:
            ax._arpes_preview_draw_cid = canvas.mpl_connect("draw_event", cache_background)
            ax._arpes_preview_resize_cid = canvas.mpl_connect(
                "resize_event", invalidate_background
            )
        except (AttributeError, RuntimeError):
            ax._arpes_preview_canvas = None

    @staticmethod
    def _preview_2d_rgba(preview_img, display_cmap, level_info):
        low = float(level_info["black_value"])
        high = float(level_info["white_value"])
        span = max(high - low, 1e-12)
        normalized = (np.asarray(preview_img) - low) / span
        return np.asarray(display_cmap(normalized, bytes=True), dtype=np.uint8)

    @staticmethod
    def _preview_resample_mode(smoothing="off"):
        mode = normalize_display_smoothing(smoothing)
        if mode == "soft":
            return Image.Resampling.BILINEAR
        if mode == "smooth":
            return Image.Resampling.BICUBIC
        return Image.Resampling.NEAREST

    @staticmethod
    def _write_2d_preview_rgba(ax, canvas, preview_rgba, *, smoothing="off"):
        """Write a preview directly into the Agg buffer, bypassing imshow."""
        try:
            frame = np.asarray(canvas.buffer_rgba())
            if frame.ndim != 3 or frame.shape[2] != 4 or not frame.flags.writeable:
                return False

            height, width = frame.shape[:2]
            x0 = max(0, int(np.ceil(ax.bbox.x0)))
            x1 = min(width, int(np.floor(ax.bbox.x1)))
            y0 = max(0, height - int(np.floor(ax.bbox.y1)))
            y1 = min(height, height - int(np.ceil(ax.bbox.y0)))
            target_height = y1 - y0
            target_width = x1 - x0
            if target_height <= 0 or target_width <= 0:
                return False

            source = np.asarray(preview_rgba, dtype=np.uint8)
            if source.ndim != 3 or source.shape[2] != 4 or source.size == 0:
                return False

            # imshow(origin="lower") displays row zero at the bottom, while
            # the Agg frame buffer starts at the top.
            scaled = np.asarray(
                Image.fromarray(source[::-1]).resize(
                    (target_width, target_height),
                    resample=VisualEngine._preview_resample_mode(smoothing),
                )
            )
            destination = frame[y0:y1, x0:x1]
            alpha = scaled[..., 3]
            if np.all(alpha == 255):
                destination[...] = scaled
            elif np.all((alpha == 0) | (alpha == 255)):
                opaque = alpha == 255
                destination[opaque] = scaled[opaque]
            else:
                opacity = alpha[..., None].astype(np.float32) / 255.0
                destination[..., :3] = (
                    scaled[..., :3] * opacity
                    + destination[..., :3] * (1.0 - opacity)
                ).astype(np.uint8)
                destination[..., 3] = 255
            return True
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return False

    @staticmethod
    def _configure_2d_preview_artist(
        image,
        preview_img,
        display_cmap,
        level_info,
        extent,
        *,
        smoothing="off",
    ):
        interpolation, resample = smoothing_2d_params(smoothing)
        image.set_data(preview_img)
        image.set_cmap(display_cmap)
        image.set_clim(level_info["black_value"], level_info["white_value"])
        image.set_extent(extent)
        image.set_interpolation(interpolation)
        image.set_resample(resample)

    @staticmethod
    def _blit_2d_preview(
        ax,
        canvas,
        image,
        render_signature,
        preview_img,
        preview_rgba,
        display_cmap,
        level_info,
        extent,
        overlay_artists=(),
        *,
        smoothing="off",
    ):
        background = getattr(ax, "_arpes_preview_background", None)
        if (
            not VisualEngine._supports_2d_blit(canvas)
            or background is None
            or getattr(ax, "_arpes_preview_background_signature", None)
            != render_signature
        ):
            VisualEngine._configure_2d_preview_artist(
                image,
                preview_img,
                display_cmap,
                level_info,
                extent,
                smoothing=smoothing,
            )
            canvas.draw_idle()
            return False

        try:
            canvas.restore_region(background)
            used_direct_raster = VisualEngine._write_2d_preview_rgba(
                ax,
                canvas,
                preview_rgba,
                smoothing=smoothing,
            )
            if not used_direct_raster:
                VisualEngine._configure_2d_preview_artist(
                    image,
                    preview_img,
                    display_cmap,
                    level_info,
                    extent,
                    smoothing=smoothing,
                )
                ax.draw_artist(image)

            for spine in ax.spines.values():
                ax.draw_artist(spine)
            seen = {id(image)}
            animated_artists = []
            for artist in overlay_artists or ():
                if artist is None or id(artist) in seen:
                    continue
                seen.add(id(artist))
                if (
                    getattr(artist, "axes", None) is ax
                    and artist.get_visible()
                ):
                    if artist.get_animated():
                        animated_artists.append(artist)
                    else:
                        ax.draw_artist(artist)

            # The tooltip and RectangleSelector maintain their own blit
            # backgrounds.  Cache the newly rendered preview before animated
            # overlays are painted so all three paths can share it safely.
            ax._arpes_preview_background = canvas.copy_from_bbox(ax.bbox)
            for artist in animated_artists:
                ax.draw_artist(artist)
            canvas.blit(ax.bbox)
            return True
        except (AttributeError, RuntimeError, TypeError, ValueError):
            ax._arpes_preview_background = None
            ax._arpes_preview_background_signature = None
            VisualEngine._configure_2d_preview_artist(
                image,
                preview_img,
                display_cmap,
                level_info,
                extent,
                smoothing=smoothing,
            )
            canvas.draw_idle()
            return False

    #: 没有轴元数据时仅显示轴名，不推断物理单位。
    DEFAULT_3D_AXIS_TITLES = ("Kx", "Ky", "E")

    @staticmethod
    def _volume_ticks(values, label_count):
        """Map evenly spaced positions in the voxel grid to physical coordinates."""
        if values is None or not len(values):
            return ()
        if len(values) == 1:
            return (float(values[0]),)
        size = len(values)
        positions = np.linspace(0, size - 1, min(size, max(2, label_count)))
        ticks = []
        for position in positions:
            start = int(position)
            value = float(values[start])
            if position > start:
                value += (position - start) * (float(values[start + 1]) - value)
            ticks.append(value)
        return tuple(ticks)

    @staticmethod
    def render_axes(plotter, data_shape, coords, axis_titles=None, spacing=None,
                    full_shape=None, label_count=5):
        """重画 3D 坐标轴与刻度；axis_titles 为 X/Y/E 三条轴名。

        传 None 时使用无单位轴名。spacing 与
        full_shape 给出实际世界盒（绘制比例），坐标轴盒必须与数据体贴合；缺省时
        退回历史「每轴 200 单位」。
        """
        from bandscope.core.drawing_ratio import (
            legacy_full_spacing,
            world_lengths_from_spacing,
        )

        box_shape = tuple(int(size) for size in (full_shape or data_shape))
        box_spacing = (
            tuple(float(value) for value in spacing)
            if spacing is not None
            else legacy_full_spacing(box_shape)
        )
        box_lengths = world_lengths_from_spacing(box_shape, box_spacing)
        titles = list(VisualEngine.DEFAULT_3D_AXIS_TITLES)
        if axis_titles is not None:
            titles = [str(title or "") for title in axis_titles][:3] + [""] * 3
        try:
            # 获取物理范围用于 Title 显示
            plotter.remove_bounds_axes()
            axes = [coords.get(key) for key in ("X", "Y", "E")]
            ticks = [VisualEngine._volume_ticks(values, label_count) for values in axes]
            if not all(ticks):
                return
            # VTK needs both ends of each edge. A singleton gets one label and a blank.
            nx, ny, nz = (max(2, len(items)) for items in ticks)

            # 根据背景色自动调整标尺颜色
            bg = plotter.background_color
            # 坐标轴文字跟随界面主题，与数据色带保持独立。
            if (bg[0] > 0.9 and bg[1] > 0.9 and bg[2] > 0.9):
                ax_color = 'black'
            else:
                ax_color = theme.TEXT_2

            actor = plotter.show_bounds(
                bounds=[0.0, box_lengths[0], 0.0, box_lengths[1], 0.0, box_lengths[2]],
                grid='back', location='outer', ticks='both',
                n_xlabels=nx, n_ylabels=ny, n_zlabels=nz,
                axes_ranges=[float(fn(values)) for values in axes for fn in (np.min, np.max)],
                font_size=10, color=ax_color, fmt="%.2f", xtitle=titles[0],
                ytitle=titles[1], ztitle=titles[2], render=False)

            for i, values in enumerate(ticks):
                fmt = "%.2f"
                if len(values) < 5:
                    for precision in range(3, 16):
                        fmt = f"%.{precision}g"
                        if len({fmt % t for t in values}) == len(set(values)):
                            break
                labels = vtk.vtkStringArray()
                for value in values:
                    labels.InsertNextValue(fmt % value)
                if len(values) == 1:
                    labels.InsertNextValue("")
                actor.SetAxisLabels(i, labels)
        except Exception as e:
            print(f"Axes Error: {e}")

    #: mpl 的 XAxis/YAxis 只在 ``_autolabelpos`` 为真时自动排布标签（见
    #: ``XAxis._init`` / ``YAxis._init``）：默认位置与该标志一并恢复，
    #: 用户拖过位置后由 ``set_label_coords`` 关掉它。
    _2D_AUTO_LABEL_POSITIONS = {"x": (0.5, 0.0), "y": (0.0, 0.5)}

    @staticmethod
    def _reset_2d_axis_label(ax, axis_key):
        """恢复 matplotlib 的自动标签位置。"""
        axis = ax.xaxis if axis_key == "x" else ax.yaxis
        if axis_key == "x":
            transform = mtransforms.blended_transform_factory(
                ax.transAxes, mtransforms.IdentityTransform()
            )
        else:
            transform = mtransforms.blended_transform_factory(
                mtransforms.IdentityTransform(), ax.transAxes
            )
        axis.label.set_transform(transform)
        axis.label.set_position(VisualEngine._2D_AUTO_LABEL_POSITIONS[axis_key])
        axis._autolabelpos = True

    @staticmethod
    def reset_2d_axis_labels(ax):
        """把横纵轴标签交还给 matplotlib 的自动排布。

        ``ax_2d`` 是 2D 图像与 1D / 瀑布 / 对比页共用的坐标系：2D 页拖过轴标题
        后 ``_autolabelpos`` 是关着的，1D 页渲染前不清回来，标签会停在画布外。
        """
        for axis_key in ("x", "y"):
            VisualEngine._reset_2d_axis_label(ax, axis_key)

    @staticmethod
    def _apply_2d_axis_titles(ax, titles, positions=None):
        """写入横纵轴标题；``positions`` 是拖动后的相对绘图区坐标。"""
        positions = positions or {}
        for axis_key in ("x", "y"):
            axis = ax.xaxis if axis_key == "x" else ax.yaxis
            axis.set_label_text(
                str(titles.get(axis_key) or ""),
                color=theme.TEXT_1,
                fontfamily=theme.MPL_FONT_FAMILIES,
            )
            position = positions.get(axis_key)
            if position is None:
                VisualEngine._reset_2d_axis_label(ax, axis_key)
            else:
                axis.set_label_coords(float(position[0]), float(position[1]))

    @staticmethod
    def _2d_title_signature(axis_titles):
        """轴标题文字签名；标题变化会让快速刷新缓存的底图失效。"""
        if axis_titles is None:
            return None
        return tuple(str(axis_titles.get(axis_key) or "") for axis_key in ("x", "y"))

    @staticmethod
    def render_2d_slice(
        ax,
        canvas,
        data,
        slice_info,
        levels_params,
        coords,
        cmap="magma",
        *,
        quality="exact",
        overlay_artists=(),
        axis_titles=None,
        axis_title_positions=None,
        display_fields=None,
        aspect=None,
        smoothing="off",
    ):
        """画 2D 图像；axis_titles 是 {"x": ..., "y": ...} 轴标题。

        标题为空串表示隐藏该轴；axis_title_positions 给的是相对绘图区坐标
        （用户拖过的位置），缺省时恢复 matplotlib 的自动排布。axis_titles
        为 None 表示这次渲染不管理轴标题（标签按重建路径的 ax.clear() 走）。
        标题属于画面的一部分却不落在 ax.bbox 内，因此它进了渲染签名：
        文字一变就让快速刷新的底图作废。

        aspect 是绘制比例给出的数值宽高比（纵轴每数据单位的显示长度 ÷ 横轴每
        数据单位的显示长度）；None 表示铺满画布。比例同样进渲染签名，否则改了
        比例还会从旧底图里 blit 出过期的版式。
        """
        try:
            VisualEngine._ensure_2d_preview_cache(ax, canvas)
            ax.set_facecolor(theme.CANVAS_BG)
            for spine in ax.spines.values():
                spine.set_color(theme.BORDER_HEX)
            existing_layers = list(getattr(ax, "_arpes_enhancement_images", ()))
            if display_fields is None:
                for overlay in existing_layers:
                    if overlay.axes is not None:
                        overlay.remove()
                ax._arpes_enhancement_images = []
            has_region_layers = bool(existing_layers) or (
                display_fields is not None and any(
                    region.get("status") in {"ready", "constant"}
                    for region in display_fields.get("regions", ())
                )
            )
            b, g, w = levels_params
            xp, yp, zp = coords['X'], coords['Y'], coords['E']

            x_start, x_end = float(xp[0]), float(xp[-1])
            y_start, y_end = float(yp[0]), float(yp[-1])
            e_start, e_end = float(zp[0]), float(zp[-1])

            idx = int(slice_info["axis"])
            axis_views = {
                0: ("X", [y_start, y_end, e_start, e_end]),
                1: ("Y", [x_start, x_end, e_start, e_end]),
                2: ("E", [x_start, x_end, y_start, y_end]),
            }
            axis_label, ext = axis_views.get(idx, axis_views[2])
            img = data.T
            if slice_info.get("mode") == "integral":
                low, up = slice_info["range"]
                title = f"{axis_label}-Integral ({low}~{up})"
            else:
                title = f"{axis_label}-Slice ({slice_info['index']})"

            # 应用色阶处理
            level_info = (display_fields["background_level_info"] if display_fields is not None
                          else VisualEngine._level_info(img, (b, g, w)))
            cmap_name = getattr(cmap, "name", str(cmap))
            transfer_signature = (
                str(cmap_name),
                float(b),
                float(g),
                float(w),
                VisualEngine._locked_data_range,
            )
            title = slice_info.get("title_override", title)
            ext = slice_info.get("extent_override", ext)

            ext = [float(value) for value in ext]

            # E 轴翻转是画面镜像：像素和 E 轴刻度一起反向，坐标与点的对应关系
            # 不变（像素搬到另一端，刻度跟着搬）。ext 因此按降序交给
            # set_ylim，matplotlib 会把图像与刻度一起画成镜像。
            if slice_info.get("display_e_flip") and idx in (0, 1):
                img = np.flip(img, axis=0)
                ext[2], ext[3] = ext[3], ext[2]

            # 轴标题属于画面的一部分，但不是 ax.bbox 内的像素：标题一变就必须
            # 走整帧重绘，否则快速刷新会从旧底图里 blit 出过期的标签。
            resolved_aspect = None if aspect is None else float(aspect)
            resolved_smoothing = normalize_display_smoothing(smoothing)
            interpolation, resample = smoothing_2d_params(resolved_smoothing)
            render_signature = (
                slice_info.get("mode", "slice"),
                int(idx),
                tuple(img.shape),
                VisualEngine._2d_title_signature(axis_titles),
                display_fields is not None,
                resolved_aspect,
                resolved_smoothing,
            )
            image = getattr(ax, "_arpes_image", None)
            can_update = (
                image is not None
                and getattr(ax, "_arpes_render_signature", None) == render_signature
                and getattr(image, "axes", None) is ax
                and image in ax.images
            )
            is_preview = str(getattr(quality, "value", quality)).lower() == "preview"
            same_extent = bool(
                can_update
                and np.allclose(
                    np.asarray(image.get_extent(), dtype=np.float64),
                    np.asarray(ext, dtype=np.float64),
                    rtol=0.0,
                    atol=1e-12,
                )
            )
            if is_preview and can_update and same_extent and not has_region_layers:
                preview_img = img
                if getattr(image, "_arpes_transfer_signature", None) == transfer_signature:
                    display_cmap = image.get_cmap()
                else:
                    display_cmap = VisualEngine._leveled_cmap(cmap, level_info)
                preview_rgba = VisualEngine._preview_2d_rgba(
                    preview_img,
                    display_cmap,
                    level_info,
                )
                return VisualEngine._blit_2d_preview(
                    ax,
                    canvas,
                    image,
                    render_signature,
                    preview_img,
                    preview_rgba,
                    display_cmap,
                    level_info,
                    ext,
                    overlay_artists=overlay_artists,
                    smoothing=resolved_smoothing,
                )

            ax._arpes_preview_background = None
            ax._arpes_preview_background_signature = None
            display_cmap = VisualEngine._leveled_cmap(cmap, level_info)
            # 正式图与预览图按当前页面三态平滑设置选择同一种取样。
            if can_update:
                image.set_data(img)
                image.set_cmap(display_cmap)
                image.set_clim(level_info["black_value"], level_info["white_value"])
                image.set_extent(ext)
                image.set_interpolation(interpolation)
                image.set_resample(resample)
                VisualEngine._update_2d_colorbar(ax, image, level_info)
            else:
                VisualEngine.clear_2d_colorbar(ax)
                ax.clear()
                image = ax.imshow(
                    img,
                    cmap=display_cmap,
                    aspect='auto',
                    origin='lower',
                    extent=ext,
                    interpolation=interpolation,
                    resample=resample,
                    vmin=level_info["black_value"],
                    vmax=level_info["white_value"],
                )
                VisualEngine._add_2d_colorbar(ax, image, level_info)

            ax._arpes_image = image
            ax._arpes_render_signature = render_signature
            image._arpes_transfer_signature = transfer_signature
            ax.set_xlim(ext[0], ext[1])
            ax.set_ylim(ext[2], ext[3])

            ax.set_title(title, color=theme.TEXT_1)

            # 额外加固：强制坐标轴刻度显示
            ax.tick_params(colors=theme.TEXT_2)
            if axis_titles is not None:
                VisualEngine._apply_2d_axis_titles(
                    ax, axis_titles, axis_title_positions
                )
            if display_fields is not None:
                from bandscope.rendering.local_enhancement import draw_region_layers_2d, region_layers_2d
                layers = region_layers_2d(display_fields, data, slice_info, coords)
                ax._arpes_enhancement_images = draw_region_layers_2d(
                    ax, layers, cmap, existing=existing_layers,
                    interpolation=interpolation, resample=resample)
                ax.set_xlim(ext[0], ext[1])
                ax.set_ylim(ext[2], ext[3])
                colorbar = getattr(ax, "_arpes_colorbar", None)
                if colorbar is not None:
                    colorbar.set_label("Background intensity", color='white')
            elif hasattr(ax, "_arpes_enhancement_facecolor"):
                ax.set_facecolor(ax._arpes_enhancement_facecolor)
                del ax._arpes_enhancement_facecolor

            # 图像比例由绘制比例决定，不能跟随窗口宽高比：固定比例时 matplotlib
            # 在每次绘制时把画幅收进给定的位置并按需留白，窗口缩放不需要重新布局，
            # 图像也永远不会被拉扁。放在增强图层之后设置，区域层新建时带上的
            # aspect 不会覆盖它。
            if resolved_aspect is None:
                ax.set_aspect("auto")
            else:
                ax.set_aspect(resolved_aspect, adjustable="box", anchor="C")
            canvas.draw_idle()

        except Exception as e:
            print(f"2D Render Error: {e}")

class VolumeRenderSession:
    """Persistent VTK volume scene backed by retained NumPy buffers."""

    OPACITY_MAPS = display_transfer.OPACITY_MAPS

    def __init__(self, plotter):
        self.plotter = plotter
        self.grid = None
        self.volume = None
        self.host_buffer = None
        self.level_data = None
        self.has_mask = False
        self.vtk_scalars = None
        self.shape = None
        self.data_token = None
        self.level_info = None
        self._style_signature = None
        self._display_signature = None
        self._legend_lut = None
        self._clip_signature = None
        self._grid_angle = 0.0
        self._axes_signature = None
        self._axes_state = None
        self._domain_signature = None
        self._spacing = None
        self.opacity_multiplier = None
        self.alpha_channel = None
        self.display_channel = None
        self.finite_flat = None
        self._alpha_state = None
        #: 最近一次 render 的不透明度模式与样式参数；揭示结束时要按它们还原样式。
        self.opac_mode = "linear"
        self._last_style = None
        #: 正在进行的逐体素揭示（入场叠加层）；没有时为 None。
        self._reveal = None
        self.rebuild_count = 0
        self.data_update_count = 0
        self.render_count = 0

    @staticmethod
    def _array_token(data):
        source = np.asarray(data)
        pointer = int(source.__array_interface__["data"][0]) if source.size else 0
        return pointer, tuple(source.shape), tuple(source.strides), source.dtype.str

    @property
    def active(self):
        return self.volume is not None and self.grid is not None

    def world_frame(self):
        """紧凑体素索引 → 场景坐标的换算：``(origin, spacing)``；未渲染时为 None。

        掩膜路径把 ROI 起点写进 ``grid.origin``，非掩膜路径用非零 extent 表示同一个
        起点；两条路径的世界坐标都是 ``origin + 索引 * spacing``。入场叠加层的
        粒子必须落在同一套坐标上才能与体素重合。
        """
        grid = self.grid
        if grid is None:
            return None
        spacing = tuple(float(value) for value in grid.spacing)
        origin = tuple(
            float(grid.origin[axis]) + int(grid.extent[2 * axis]) * spacing[axis]
            for axis in range(3)
        )
        return origin, spacing

    def domain(self):
        """当前渲染的数据域：``(完整形状, data_bounds)``；未渲染时为 None。"""
        if self._domain_signature is None:
            return None
        full_shape, bounds = self._domain_signature
        return tuple(int(size) for size in full_shape), tuple(int(v) for v in bounds)

    def clear(self, *, render=False):
        try:
            self.plotter.remove_actor("main_vol", render=False)
        except Exception:
            pass
        VisualEngine.clear_3d_colorbar(self.plotter)
        self.grid = None
        self.volume = None
        self.host_buffer = None
        self.vtk_scalars = None
        self.level_data = None
        self.has_mask = False
        self.shape = None
        self.data_token = None
        self.level_info = None
        self._style_signature = None
        self._display_signature = None
        self._legend_lut = None
        self._clip_signature = None
        self._grid_angle = 0.0
        self._axes_signature = None
        self._axes_state = None
        self._domain_signature = None
        self._spacing = None
        self.alpha_channel = None
        self.display_channel = None
        self.finite_flat = None
        self._alpha_state = None
        self._reveal = None
        if render:
            self.plotter.render()

    def export_display_arrays(self):
        """当前画面的逐体素显示数组：VTK 点序的 ``(N, 2)``（颜色坐标 + 最终 alpha）。

        显示路径（局部增强 / 独立不透明度）直接拷贝显示通道；plain 路径按当前
        ``level_info`` 与不透明度模式物化成同一套「颜色坐标 + alpha」，并乘上插件
        倍率。拿不到时返回 None。映射滑移用它取「上一页」与「新页」两侧的数组。
        """
        if not self.active or self.level_data is None or not self.level_info:
            return None
        size = int(np.asarray(self.level_data).size)
        channel = self.display_channel
        if channel is not None and channel.buffer.shape[0] == size:
            return np.array(channel.buffer, dtype=np.float32, copy=True)
        try:
            color, alpha = display_transfer.channels(
                self.level_data, self.level_info, self.opac_mode
            )
        except Exception as exc:
            print(f"Display arrays unavailable: {exc}")
            return None
        opacity = np.asarray(alpha, dtype=np.float32)
        if self.opacity_multiplier is not None:
            gain = np.asarray(self.opacity_multiplier, dtype=np.float32)
            opacity = np.clip(opacity * gain[None, None, :], 0.0, 1.0)
        result = np.empty((size, 2), dtype=np.float32)
        result[:, 0] = np.asarray(color, dtype=np.float32).ravel(order="F")
        result[:, 1] = opacity.ravel(order="F")
        return result

    def set_opacity_multiplier(self, multiplier, energy_length):
        """设置能量方向的一维透明度倍率；None 表示回到原有单分量渲染。"""
        if multiplier is None:
            self.opacity_multiplier = None
            self._release_alpha_channel()
            return
        self.opacity_multiplier = normalize_opacity_multiplier(multiplier, energy_length)

    def _release_alpha_channel(self):
        """丢弃独立 alpha 通道并让 mapper 回到单分量颜色传递函数。"""
        self._alpha_state = None
        channel = self.alpha_channel
        self.alpha_channel = None
        if channel is None:
            return
        channel.detach()
        # 不透明度传递函数要跟着切回“强度 → 不透明度”，否则会停留在恒等映射上。
        self._style_signature = None

    def _ensure_alpha_channel(self):
        """按当前倍率维护二分量通道；返回通道是否可用。"""
        if self.opacity_multiplier is None or self.volume is None or self.grid is None:
            self._release_alpha_channel()
            return False
        channel = self.alpha_channel
        if channel is not None and channel.buffer.shape[0] != int(self.host_buffer.size):
            channel.detach()
            channel = None
            self.alpha_channel = None
            self._style_signature = None
        if channel is None:
            self.alpha_channel = VolumeAlphaChannel(
                self.volume, self.grid, self.host_buffer, self.finite_flat
            )
            self.alpha_channel.attach()
            self._style_signature = None
        return True

    def _attach_alpha_channel(self):
        """建好/切换到独立 alpha 通道。

        必须在 ``_update_style`` **之前**做：不透明度传递函数的含义随分量数改变。
        失败时退回单分量渲染——视图打不开比效果没上严重得多。
        """
        if self.opacity_multiplier is None:
            self._release_alpha_channel()
            return
        try:
            self._ensure_alpha_channel()
        except Exception as exc:
            print(f"Alpha channel unavailable: {exc}")
            self._drop_alpha_effect()

    def _fill_alpha_channel(self, levels_params, opac_mode, include_zero=False):
        """填写 alpha 值。

        必须在 ``_update_style`` **之后**做：逐体素的基础不透明度来自它算出的
        ``level_info``。
        """
        if self.opacity_multiplier is None or self.alpha_channel is None:
            return
        try:
            self._update_alpha_channel(levels_params, opac_mode, include_zero)
        except Exception as exc:
            print(f"Alpha channel update failed: {exc}")
            self._drop_alpha_effect()

    def _drop_alpha_effect(self):
        """放弃插件效果，回到原有单分量渲染路径。"""
        self.opacity_multiplier = None
        self._style_signature = None
        try:
            self._release_alpha_channel()
        except Exception:
            self.alpha_channel = None
            self._alpha_state = None

    def _update_alpha_channel(self, levels_params, opac_mode, include_zero=False):
        if self.opacity_multiplier is None or self.alpha_channel is None:
            return
        state_key = (
            tuple(float(value) for value in levels_params),
            str(opac_mode),
            bool(include_zero),
            VisualEngine._locked_data_range,
            self.data_token,
        )
        self.alpha_channel.apply(
            self.opacity_multiplier, opac_mode, self.level_info, state_key
        )
        self._alpha_state = state_key

    def render(
        self,
        data,
        levels_params,
        opac_mode,
        *,
        clip_ranges=None,
        show_axes=True,
        core_coords=None,
        cmap="magma",
        quality="exact",
        quality_config=None,
        force_data=False,
        data_bounds=None,
        full_shape=None,
        spacing=None,
        include_zero=False,
        opacity_multiplier=None,
        axis_titles=None,
        display_fields=None,
        display_token=None,
        rotation_angle=0.0,
        render=True,
    ):
        source = np.asarray(data, dtype=np.float32)
        if source.ndim != 3:
            raise ValueError("Persistent volume rendering requires a 3D array.")
        self.opac_mode = str(opac_mode)
        self._last_style = (
            tuple(float(value) for value in levels_params),
            str(opac_mode),
            str(cmap),
            bool(include_zero),
        )

        saved_camera = None
        if self.active:
            try:
                saved_camera = self.plotter.camera_position
            except Exception:
                pass

        token = self._array_token(source)
        normalized_full_shape = tuple(int(size) for size in (full_shape or source.shape))
        from bandscope.core.drawing_ratio import legacy_full_spacing

        normalized_spacing = (
            tuple(float(value) for value in spacing)
            if spacing is not None
            else legacy_full_spacing(normalized_full_shape)
        )
        normalized_bounds = (
            tuple(int(value) for value in data_bounds)
            if data_bounds is not None
            else (
                0,
                normalized_full_shape[0] - 1,
                0,
                normalized_full_shape[1] - 1,
                0,
                normalized_full_shape[2] - 1,
            )
        )
        if len(normalized_bounds) != 6:
            raise ValueError("Volume data bounds must contain six inclusive indices.")
        expected_shape = tuple(
            normalized_bounds[2 * axis + 1] - normalized_bounds[2 * axis] + 1
            for axis in range(3)
        )
        if any(
            normalized_bounds[2 * axis] < 0
            or normalized_bounds[2 * axis + 1] < normalized_bounds[2 * axis]
            or normalized_bounds[2 * axis + 1] >= normalized_full_shape[axis]
            for axis in range(3)
        ):
            raise ValueError(
                f"Volume data bounds {normalized_bounds} exceed full shape "
                f"{normalized_full_shape}."
            )
        if tuple(source.shape) != expected_shape:
            raise ValueError(
                f"Volume data shape {source.shape} does not match data bounds "
                f"{normalized_bounds}; expected {expected_shape}."
            )
        domain_signature = (normalized_full_shape, normalized_bounds)
        has_mask = (not np.all(np.isfinite(source))
                    if force_data or token != self.data_token else self.has_mask)
        if (
            not self.active
            or self.shape != tuple(source.shape)
            or self._domain_signature != domain_signature
            or self._spacing != normalized_spacing
            or self.has_mask != has_mask
        ):
            self._build_scene(
                source,
                levels_params,
                opac_mode,
                cmap,
                data_bounds=normalized_bounds,
                full_shape=normalized_full_shape,
                spacing=normalized_spacing,
                include_zero=bool(include_zero),
                masked=has_mask,
            )
        elif force_data or token != self.data_token:
            self._attach_data(source)

        # 倍率与数据同行，长度按数据的能量轴校验；None 表示不使用插件效果。
        self.set_opacity_multiplier(opacity_multiplier, int(source.shape[2]))
        # 先建通道、再定样式、最后填值：三步的顺序都不能换，见各自文档。
        if display_fields is not None or float(levels_params[1]) != 50.:
            from bandscope.rendering.local_enhancement import apply_volume_display
            self._release_alpha_channel()
            signature = (
                "display", tuple(float(v) for v in levels_params), str(opac_mode),
                str(cmap), self.data_token, bool(include_zero),
                VisualEngine._locked_data_range,
                None if self.opacity_multiplier is None else tuple(self.opacity_multiplier),
            )
            # 增强区域自带颜色通道：用调用方给的递增 token 判断是否需要重传，
            # 避免相机/坐标轴/标题等刷新把两份体素数组整块再写一遍。
            color_token = (display_fields.get("color_token", display_token)
                           if display_fields is not None else None)
            alpha_token = (display_fields.get("alpha_token", display_token)
                           if display_fields is not None else None)
            display_signature = (
                "enhancement", color_token, alpha_token, str(cmap),
                None if self.opacity_multiplier is None else tuple(self.opacity_multiplier),
            )
            changed = (display_fields is None and signature != self._style_signature)
            changed = changed or (display_fields is not None and (
                display_token is None or display_signature != self._display_signature))
            if changed:
                if display_fields is None:
                    self.level_info = VisualEngine._level_info(source, levels_params, include_zero=bool(include_zero))
                    color, alpha = display_transfer.channels(source, self.level_info, opac_mode)
                else:
                    self.level_info = display_fields["background_level_info"]
                    color, alpha = display_fields["color"], display_fields["alpha"]
                if self.display_channel is None:
                    self.display_channel = VolumeAlphaChannel(self.volume, self.grid, color, self.finite_flat)
                previous_display = self._display_signature
                apply_volume_display(
                    self.display_channel, color, alpha, cmap, self.opacity_multiplier,
                    update_color=(display_fields is None or display_token is None
                                  or previous_display is None or previous_display[1] != color_token),
                    update_alpha=(display_fields is None or display_token is None
                                  or previous_display is None or previous_display[2] != alpha_token
                                  or previous_display[4] != display_signature[4]),
                )
                self._style_signature = signature if display_fields is None else None
                self._display_signature = display_signature if display_fields is not None else None
            if display_fields is not None:
                distance = float(display_fields.get(
                    "opacity_unit_distance", self.volume.GetProperty().GetScalarOpacityUnitDistance(),
                ))
                self.volume.GetProperty().SetScalarOpacityUnitDistance(distance)
            try:
                scalar_bar = self.plotter.scalar_bars[VisualEngine.COLORBAR_TITLE]
                lut = VisualEngine._3d_colorbar_lut(cmap, self.level_info)
                scalar_bar.SetLookupTable(lut)
                self._legend_lut = lut
                VisualEngine._apply_3d_colorbar_ticks(self.plotter, self.level_info, normalized=True)
            except (KeyError, AttributeError):
                pass
        else:
            if self.display_channel is not None:
                self.display_channel.detach()
                self.display_channel = None
                self._display_signature = None
                self._style_signature = None
            self._attach_alpha_channel()
            self._update_style(levels_params, opac_mode, cmap, include_zero=bool(include_zero))
            self._fill_alpha_channel(levels_params, opac_mode, bool(include_zero))
            try:
                scalar_bar = self.plotter.scalar_bars[VisualEngine.COLORBAR_TITLE]
                scalar_bar.SetLookupTable(self.volume.mapper.lookup_table)
                self._legend_lut = None
            except (KeyError, AttributeError):
                pass
        self.rotate_grid(rotation_angle, clip_ranges)
        self._update_axes(bool(show_axes), core_coords, axis_titles)
        self._set_interactive_quality(quality, quality_config)

        if saved_camera is not None:
            try:
                self.plotter.camera_position = saved_camera
            except Exception:
                pass
        if self._reveal is not None:
            self._reveal.after_render()
        if render:
            self.plotter.render()
        self.render_count += 1
        return self.volume

    def _build_scene(
        self,
        data,
        levels_params,
        opac_mode,
        cmap,
        *,
        data_bounds,
        full_shape,
        spacing,
        include_zero=False,
        masked=False,
    ):
        self.clear(render=False)
        shape = tuple(int(size) for size in data.shape)
        spacing = tuple(float(value) for value in spacing)
        self._spacing = spacing
        # Preserve absolute full-domain voxel indices in VTK itself.  Moving
        # ImageData.origin for every ROI leaves the compact texture zero-based
        # and has produced stale texture/transform behaviour on some integrated
        # GPU drivers after a second crop.  A non-zero extent carries the same
        # compact point count while making the ROI's absolute X/Y/E indices
        # explicit and keeping the dataset origin stable across scope changes.
        # 掩膜（裁空留下的 NaN 空缺）是例外：它必须零基，见 build_volume_grid。
        self.grid = build_volume_grid(shape, data_bounds, spacing, masked=masked)
        if tuple(int(size) for size in self.grid.dimensions) != shape:
            raise ValueError(
                f"VTK extent {data_bounds} produced dimensions "
                f"{self.grid.dimensions}, expected {shape}."
            )
        self._attach_data(data)
        self.level_info = VisualEngine._level_info(
            data,
            levels_params,
            include_zero=include_zero,
        )
        display_cmap = VisualEngine._leveled_cmap(cmap, self.level_info)
        opacity = self._opacity_values(opac_mode, self.level_info)
        self.volume = self.plotter.add_volume(
            self.grid,
            scalars="values",
            cmap=display_cmap,
            opacity=opacity,
            clim=[self.level_info["black_value"], self.level_info["white_value"]],
            show_scalar_bar=True,
            scalar_bar_args=VisualEngine._3d_colorbar_args(self.plotter),
            mapper="gpu" if self.has_mask else "smart",
            name="main_vol",
            render=False,
        )
        configure_volume_mask(self.volume, self.grid, data)
        self.shape = shape
        self._style_signature = None
        self._clip_signature = None
        self._axes_signature = None
        self._domain_signature = (tuple(full_shape), tuple(data_bounds))
        self.rebuild_count += 1

    def _attach_data(self, data):
        self.level_data = np.asarray(data, dtype=np.float32)
        self.has_mask = not np.all(np.isfinite(self.level_data))
        buffer = np.asfortranarray(np.nan_to_num(self.level_data) if self.has_mask else self.level_data)
        flat = buffer.ravel(order="F")
        if self.vtk_scalars is None:
            vtk_scalars = numpy_to_vtk(flat, deep=False)
            vtk_scalars.SetName("values")
            self.grid.GetPointData().SetScalars(vtk_scalars)
            self.vtk_scalars = vtk_scalars
        else:
            # add_volume keeps a shallow copy of the ImageData and therefore
            # retains this vtkDataArray object.  Replacing the grid's scalar
            # object leaves the mapper connected to the old array.  Repoint
            # the existing shared array instead so an exact same-shape result
            # immediately invalidates the GPU volume texture.
            self.vtk_scalars.SetVoidArray(flat, int(flat.size), 1)

        self.vtk_scalars.Modified()
        self.grid.GetPointData().Modified()
        self.grid.Modified()
        if self.volume is not None:
            configure_volume_mask(self.volume, self.grid, data)
            self.volume.mapper.Modified()
        self.host_buffer = buffer
        self.finite_flat = (
            np.isfinite(self.level_data).ravel(order="F") if self.has_mask else None
        )
        self.shape = tuple(buffer.shape)
        self.data_token = self._array_token(data)
        self.level_info = None
        self._style_signature = None
        # A forced refresh (e.g. recipe restore) can preserve display tokens.
        # Rebuild the scalar levels and both display channels for this data.
        self._display_signature = None
        self._alpha_state = None
        if self.alpha_channel is not None:
            if self.alpha_channel.buffer.shape[0] == int(buffer.size):
                # 二分量网格与单分量网格共享结构；数据更新时只重写强度分量，
                # alpha 分量由 _update_alpha_channel 按当前参数补齐。
                # 掩膜必须一起换：同一形状、不同帧的缺失区域可以不一样，沿用
                # 旧掩膜会把新帧里已经有效的体素继续压成透明。
                self.alpha_channel.refresh_intensity(flat, self.finite_flat)
            else:
                self._release_alpha_channel()
        self.data_update_count += 1

    def _update_style(self, levels_params, opac_mode, cmap, *, include_zero=False):
        # 二分量模式下第二个分量已经是最终 alpha，不透明度传递函数必须是恒等
        # 映射；否则 alpha 会再被“强度 → 不透明度”折线按错误的定义域查一次表。
        alpha_active = self.alpha_channel is not None
        signature = (
            tuple(float(value) for value in levels_params),
            str(opac_mode),
            str(cmap),
            self.data_token,
            bool(include_zero),
            VisualEngine._locked_data_range,
            alpha_active,
        )
        if signature == self._style_signature:
            return
        self.level_info = VisualEngine._level_info(
            self.level_data,
            levels_params,
            include_zero=include_zero,
        )
        display_cmap = VisualEngine._leveled_cmap(cmap, self.level_info)
        colors = display_cmap(np.linspace(0.0, 1.0, 256), bytes=True).astype(np.float64) / 255.
        low = float(self.level_info["black_value"])
        high = float(self.level_info["white_value"])
        if high <= low:
            high = low + 1.0

        color_function = vtk.vtkColorTransferFunction()
        for index, rgba in enumerate(colors):
            value = low + (high - low) * index / max(len(colors) - 1, 1)
            color_function.AddRGBPoint(value, float(rgba[0]), float(rgba[1]), float(rgba[2]))

        if alpha_active:
            opacity_function = identity_opacity_function()
        else:
            opacity_function = vtk.vtkPiecewiseFunction()
            opacity_values = self._opacity_values(opac_mode, self.level_info)
            for index, opacity in enumerate(opacity_values):
                value = low + (high - low) * index / max(len(opacity_values) - 1, 1)
                opacity_function.AddPoint(value, float(opacity))

        prop = self.volume.GetProperty()
        if self._domain_signature is not None:
            distance = display_transfer.volume_unit_distance(self.shape, self._spacing)
            if distance > 0.0:
                prop.SetScalarOpacityUnitDistance(distance)
        prop.SetColor(color_function)
        try:
            self.volume.mapper.scalar_range = (low, high)
            self.volume.mapper.lookup_table.apply_cmap(display_cmap, n_values=256)
            self.volume.mapper.lookup_table.scalar_range = (low, high)
        except Exception:
            pass
        # 必须放在查色表操作之后：PyVista 的 apply_cmap 会用查色表重建体属性的
        # 不透明度折线，先设会被覆盖回 256 点的强度映射。
        prop.SetScalarOpacity(opacity_function)
        VisualEngine._apply_3d_colorbar_ticks(self.plotter, self.level_info)
        self._style_signature = signature

    def restore_style(self) -> None:
        """按最近一次 render 的样式参数重算颜色与不透明度传递函数。

        逐体素揭示结束、通道摘掉之后调用：二分量期间体属性上挂的是恒等不透明度
        映射，摘掉通道后必须换回「强度 → 不透明度」折线，否则单分量数据会被按
        错误的定义域查表。
        """
        if self._last_style is None or self.volume is None:
            return
        levels_params, opac_mode, cmap, include_zero = self._last_style
        self._style_signature = None
        self._update_style(levels_params, opac_mode, cmap, include_zero=include_zero)

    def _opacity_values(self, opac_mode, level_info):
        # Initial construction only: nonlinear styles subsequently upload their
        # final color/alpha channels, before the first render. The linear fast
        # path can use the original opacity knots directly.
        values = self.OPACITY_MAPS.get(str(opac_mode), self.OPACITY_MAPS["linear"])
        return display_transfer.mapped_opacity(values, level_info)

    def rotate_grid(self, angle, clip_ranges=None):
        if angle or self._grid_angle:
            bounds = self._domain_signature[1]
            set_volume_rotation(self.volume, angle, bounds, self._spacing)
            self._grid_angle = angle
            if angle and clip_ranges is None:
                clip_ranges = volume_clip(bounds, self._spacing)
        self._update_clipping(clip_ranges)

    def _update_clipping(self, clip_ranges):
        signature = None if clip_ranges is None else tuple(float(value) for value in clip_ranges)
        if signature == self._clip_signature or self.volume is None:
            return
        mapper = self.volume.mapper
        if signature is None:
            mapper.RemoveAllClippingPlanes()
        else:
            r = signature
            planes = vtk.vtkPlaneCollection()
            specs = [
                ((r[0], 0, 0), (1, 0, 0)),
                ((r[1], 0, 0), (-1, 0, 0)),
                ((0, r[2], 0), (0, 1, 0)),
                ((0, r[3], 0), (0, -1, 0)),
                ((0, 0, r[4]), (0, 0, 1)),
                ((0, 0, r[5]), (0, 0, -1)),
            ]
            for origin, normal in specs:
                plane = vtk.vtkPlane()
                plane.SetOrigin(origin)
                plane.SetNormal(normal)
                planes.AddItem(plane)
            mapper.SetClippingPlanes(planes)
        self._clip_signature = signature

    def update_theme(self):
        VisualEngine.apply_3d_text_theme(self.plotter)
        if not self.active:
            return
        state = getattr(self, "_axes_state", None)
        if state is not None:
            self._axes_signature = None
            self._update_axes(*state)

    def update_viewport_layout(self, width, height):
        """Only the axis actor and scalar bar need to change on a grid resize."""
        state = getattr(self, "_axes_state", None)
        titles = state[2] if state and state[0] else None
        long_title = titles is not None and any(len(str(title or "")) > 8 for title in titles)
        scale, labels, horizontal = VisualEngine.volume_viewport_layout(
            width, height, long_title=long_title)
        bar = VisualEngine.layout_volume_legend(
            self.plotter, horizontal, inset=long_title and min(width, height) >= 320)
        if bar is not None and self.level_info is not None:
            # The lower corner of the cube projects onto the centre of a
            # compact legend. Keep both endpoints and restore the midpoint
            # on enlargement. Never edit the volume mapper's lookup table.
            lut = self._legend_lut
            if lut is not None and bar.GetLookupTable() is lut:
                if lut.GetNumberOfAnnotatedValues() != (2 if horizontal else 3):
                    values = {0.: "black_value", 1.: "white_value"}
                    if not horizontal:
                        values[.5] = "gray_value"
                    lut.ResetAnnotations()
                    lut.annotations = {k: VisualEngine._format_level_tick(self.level_info[v])
                                       for k, v in values.items()}
            elif not bar.GetDrawAnnotations() and bar.GetUseCustomLabels():
                ticks = VisualEngine._level_ticks(self.level_info)
                if horizontal and len(ticks) == 3:
                    ticks = ticks[::2]
                current = bar.GetCustomLabels()
                if current is not None and current.GetNumberOfValues() != len(ticks):
                    levels = vtk.vtkDoubleArray()
                    for tick in ticks:
                        levels.InsertNextValue(tick)
                    bar.SetCustomLabels(levels)
                    bar.SetNumberOfLabels(len(ticks))
        if labels != getattr(self, "_axis_label_count", 5):
            self._axis_label_count = labels
            if state is not None and self.active:
                self._update_axes(*state)
        return scale

    def _update_axes(self, show_axes, coords, axis_titles=None):
        self._axes_state = bool(show_axes), coords, axis_titles
        box_spacing = getattr(self, "_spacing", None)
        domain = getattr(self, "_domain_signature", None)
        box_full_shape = domain[0] if domain is not None else None
        coord_signature = None
        if show_axes and coords:
            coord_signature = tuple(
                VisualEngine._volume_ticks(coords.get(key), getattr(self, "_axis_label_count", 5))
                for key in ("X", "Y", "E")
            )
        # 轴名要进签名：坐标没变但改了名时同样需要重画。隐藏状态下也记名字，
        # 这样先改名、后打开坐标轴开关能直接生效。
        title_signature = (
            None
            if axis_titles is None
            else tuple(str(title or "") for title in axis_titles)
        )
        signature = (
            bool(show_axes), coord_signature, title_signature,
            box_spacing, box_full_shape, getattr(self, "_axis_label_count", 5),
        )
        if signature == self._axes_signature:
            return
        if show_axes and coords:
            VisualEngine.render_axes(
                self.plotter, self.grid.dimensions, coords, axis_titles=axis_titles,
                spacing=box_spacing, full_shape=box_full_shape,
                label_count=getattr(self, "_axis_label_count", 5),
            )
        else:
            self.plotter.remove_bounds_axes()
        self._axes_signature = signature

    def _set_interactive_quality(self, quality, quality_config=None):
        if self.volume is None:
            return
        configure_volume_quality(self.volume, self.plotter, quality, quality_config)
