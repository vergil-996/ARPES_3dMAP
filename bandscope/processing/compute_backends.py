from __future__ import annotations

import os
import ctypes
import threading
from abc import ABC, abstractmethod
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

import numpy as np
from scipy.ndimage import rotate as ndimage_rotate

from bandscope.contracts.compute import DEFAULT_RESOURCE_BUDGET, ResourceBudget


@dataclass(frozen=True)
class ComputeJob:
    """One backend job: operation name plus keyword payload.

    Mirrors the shape used by ``bandscope.rendering.refresh_pipeline`` so the two
    packages can exchange jobs without importing each other.  Defined locally
    against ``bandscope.contracts.compute`` instead of importing the renderer,
    which removes the processing -> rendering reverse dependency.
    """

    operation: str
    payload: Mapping[str, Any]


@dataclass
class ComputeResult:
    """One backend result: value, backend name and mutable metadata."""

    value: Any
    backend: str = "CPU"
    metadata: Dict[str, Any] = field(default_factory=dict)


def physical_memory_bytes():
    """Best-effort physical-memory query without an additional dependency."""
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("length", ctypes.c_ulong),
                ("memory_load", ctypes.c_ulong),
                ("total_phys", ctypes.c_ulonglong),
                ("avail_phys", ctypes.c_ulonglong),
                ("total_page_file", ctypes.c_ulonglong),
                ("avail_page_file", ctypes.c_ulonglong),
                ("total_virtual", ctypes.c_ulonglong),
                ("avail_virtual", ctypes.c_ulonglong),
                ("avail_extended_virtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.total_phys)
    try:
        return int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, OSError, ValueError):
        return 8 * 1024 ** 3


def recommended_host_cache_budget():
    return int(min(4 * 1024 ** 3, physical_memory_bytes() * 0.20))


class ArrayLRUCache:
    """Byte-budgeted cache for computed NumPy volumes."""

    def __init__(self, max_bytes=None):
        self.max_bytes = int(max_bytes or recommended_host_cache_budget())
        self.current_bytes = 0
        self._items = OrderedDict()
        self._lock = threading.RLock()

    def get(self, key, default=None):
        with self._lock:
            item = self._items.pop(key, None)
            if item is None:
                return default
            self._items[key] = item
            return item

    def put(self, key, value):
        value = np.asarray(value)
        with self._lock:
            old = self._items.pop(key, None)
            if old is not None:
                self.current_bytes -= int(old.nbytes)
            if int(value.nbytes) > self.max_bytes:
                return value
            self._items[key] = value
            self.current_bytes += int(value.nbytes)
            self._trim()
        return value

    def clear(self):
        with self._lock:
            self._items.clear()
            self.current_bytes = 0

    def set_budget(self, max_bytes):
        """调整预算并立即裁掉超出部分（多数据源共用一份全应用预算）。"""
        with self._lock:
            self.max_bytes = max(1, int(max_bytes))
            self._trim()

    def _trim(self):
        while self.current_bytes > self.max_bytes and self._items:
            _, removed = self._items.popitem(last=False)
            self.current_bytes -= int(removed.nbytes)

    def __len__(self):
        with self._lock:
            return len(self._items)


def _normalized_range(low, up, size):
    low = int(np.clip(int(low), 0, max(int(size) - 1, 0)))
    up = int(np.clip(int(up), 0, max(int(size) - 1, 0)))
    return (low, up) if low <= up else (up, low)


def _preview_stride(shape, max_voxels=2_500_000):
    voxel_count = int(np.prod(shape, dtype=np.int64))
    if voxel_count <= int(max_voxels):
        return 1
    return max(1, int(np.ceil((voxel_count / float(max_voxels)) ** (1.0 / len(shape)))))


def _embed_compact_volume(volume, scope_bounds=None, full_shape=None):
    source = np.asarray(volume, dtype=np.float32)
    if scope_bounds is None or full_shape is None:
        return source
    full_spatial_shape = tuple(int(size) for size in tuple(full_shape)[:3])
    if tuple(source.shape) == full_spatial_shape:
        return source
    bounds = tuple(int(value) for value in scope_bounds)
    if len(bounds) != 6:
        raise ValueError("Scoped volume bounds must contain six indices.")
    output = np.zeros(full_spatial_shape, dtype=np.float32)
    slices = tuple(
        slice(bounds[2 * axis], bounds[2 * axis + 1] + 1)
        for axis in range(3)
    )
    if tuple(output[slices].shape) != tuple(source.shape):
        raise ValueError(
            f"Compact volume shape {source.shape} does not match scoped target {output[slices].shape}."
        )
    output[slices] = source
    return output


class ComputeBackend(ABC):
    name = "Unknown"

    @abstractmethod
    def execute(self, job: ComputeJob) -> ComputeResult:
        raise NotImplementedError


class CpuComputeBackend(ComputeBackend):
    name = "CPU"

    def __init__(self, max_workers=None):
        detected = max(int(os.cpu_count() or 1), 1)
        self.max_workers = max(1, min(int(max_workers or detected), 16))

    def execute(self, job):
        payload = dict(job.payload)
        operation = str(job.operation)
        if operation == "rotate_volume":
            value = self.rotate_volume(payload["data"], payload.get("angle", 0.0))
        elif operation == "prepare_volume":
            value = self.prepare_volume(**payload)
        elif operation == "prepare_axis_prefix":
            axis = int(payload.pop("axis"))
            volume = self.prepare_volume(**payload)
            value = {
                "volume": volume,
                "prefix": np.cumsum(volume, axis=axis, dtype=np.float32),
            }
        elif operation == "prepare_second_derivative":
            axis = int(payload.pop("axis"))
            coordinates = payload.pop("coordinates", None)
            threshold = payload.pop("threshold", 0.0)
            volume = self.prepare_volume(**payload)
            value = {
                "volume": volume,
                "derivative": self.second_derivative(
                    volume,
                    axis=axis,
                    coordinates=coordinates,
                    threshold=threshold,
                ),
            }
        elif operation == "axis_prefix":
            value = np.cumsum(
                np.asarray(payload["data"], dtype=np.float32),
                axis=int(payload["axis"]),
                dtype=np.float32,
            )
        elif operation == "axis_range_sum":
            value = self.axis_range_sum(**payload)
        elif operation == "second_derivative":
            value = self.second_derivative(**payload)
        elif operation == "preview_downsample":
            value = self.preview_downsample(**payload)
        elif operation == "denoise_pipeline":
            from bandscope.processing.denoise_engines import DenoiseEngines

            value = DenoiseEngines.apply_pipeline(
                payload["data"],
                payload.get("methods", ()),
                max_workers=self.max_workers,
            )
        else:
            raise ValueError(f"Unsupported CPU compute operation: {operation}")
        return ComputeResult(value=value, backend=self.name)

    def prepare_volume(
        self,
        raw_data,
        t_low=0,
        t_up=0,
        angle=0.0,
        preview=False,
        max_voxels=2_500_000,
        scope_bounds=None,
        full_shape=None,
    ):
        raw_data = np.asarray(raw_data, dtype=np.float32)
        low, up = _normalized_range(t_low, t_up, raw_data.shape[3])
        if low == up:
            volume = raw_data[..., low]
        else:
            volume = np.sum(raw_data[..., low:up + 1], axis=3, dtype=np.float32)

        if abs(float(angle)) >= 1e-6:
            volume = _embed_compact_volume(
                volume,
                scope_bounds=scope_bounds,
                full_shape=full_shape,
            )
        if preview:
            volume = self.preview_downsample(volume, max_voxels=max_voxels)
        return self.rotate_volume(volume, angle)

    def rotate_volume(self, data, angle):
        source = np.asarray(data, dtype=np.float32)
        if source.ndim != 3:
            raise ValueError("Volume rotation requires a 3D array.")
        if abs(float(angle)) < 1e-6:
            return np.asfortranarray(source)

        workers = max(1, min(self.max_workers, int(source.shape[2])))
        if workers == 1 or source.shape[2] < 8:
            return np.asfortranarray(
                ndimage_rotate(
                    source,
                    float(angle),
                    axes=(0, 1),
                    reshape=False,
                    order=1,
                    mode="constant",
                    cval=0.0,
                    prefilter=True,
                )
            )

        output = np.empty(source.shape, dtype=np.float32, order="F")
        edges = np.linspace(0, source.shape[2], workers + 1, dtype=int)
        ranges = [(int(start), int(stop)) for start, stop in zip(edges[:-1], edges[1:]) if stop > start]

        def rotate_chunk(bounds):
            start, stop = bounds
            ndimage_rotate(
                source[:, :, start:stop],
                float(angle),
                axes=(0, 1),
                reshape=False,
                output=output[:, :, start:stop],
                order=1,
                mode="constant",
                cval=0.0,
                prefilter=True,
            )

        with ThreadPoolExecutor(max_workers=len(ranges)) as executor:
            list(executor.map(rotate_chunk, ranges))
        return output

    @staticmethod
    def preview_downsample(data, max_voxels=2_500_000):
        source = np.asarray(data, dtype=np.float32)
        stride = _preview_stride(source.shape, max_voxels=max_voxels)
        if stride == 1:
            return np.asfortranarray(source)
        slices = tuple(slice(None, None, stride) for _ in range(source.ndim))
        return np.asfortranarray(source[slices])

    @staticmethod
    def axis_range_sum(data, axis, low, up):
        source = np.asarray(data, dtype=np.float32)
        axis = int(axis)
        low, up = _normalized_range(low, up, source.shape[axis])
        slices = [slice(None)] * source.ndim
        slices[axis] = slice(low, up + 1)
        return np.sum(source[tuple(slices)], axis=axis, dtype=np.float32)

    @staticmethod
    def second_derivative(data, axis, coordinates=None, threshold=0.0):
        source = np.asarray(data, dtype=np.float32)
        axis = int(axis)
        if coordinates is None:
            coordinates = np.arange(source.shape[axis], dtype=np.float64)
        else:
            coordinates = np.asarray(coordinates, dtype=np.float64)
        first = np.gradient(source, coordinates, axis=axis, edge_order=2)
        result = -np.gradient(first, coordinates, axis=axis, edge_order=2)
        result[result < float(threshold)] = 0
        return np.asarray(result, dtype=np.float32, order="F")


class CupyComputeBackend(ComputeBackend):
    name = "NVIDIA GPU"

    def __init__(self):
        self._cp = None
        self._ndimage = None
        self._available = False
        self._error = None
        self._memory_budget = 0
        self._probe()

    @property
    def available(self):
        return bool(self._available)

    @property
    def error(self):
        return self._error

    @property
    def memory_budget(self):
        return int(self._memory_budget)

    def _probe(self):
        try:
            import cupy as cp
            from cupyx.scipy import ndimage as cupy_ndimage

            if int(cp.cuda.runtime.getDeviceCount()) < 1:
                raise RuntimeError("No CUDA device was detected.")
            with cp.cuda.Device(0):
                probe = cp.arange(16, dtype=cp.float32).reshape(4, 4)
                rotated_probe = cupy_ndimage.rotate(
                    probe,
                    7.0,
                    reshape=False,
                    order=1,
                    mode="constant",
                    cval=0.0,
                    prefilter=True,
                )
                float(cp.asnumpy(rotated_probe.sum()))
                free_bytes, total_bytes = cp.cuda.runtime.memGetInfo()
                reserve = 3 * 1024 ** 3
                budget = max(0, min(8 * 1024 ** 3, total_bytes // 2, free_bytes - reserve))
                if budget <= 0:
                    raise RuntimeError("CUDA has less than the required 3 GiB free-memory reserve.")
                cp.get_default_memory_pool().set_limit(size=int(budget))
            self._cp = cp
            self._ndimage = cupy_ndimage
            self._memory_budget = int(budget)
            self._available = True
        except Exception as exc:
            self._error = exc
            self._available = False

    def execute(self, job):
        if not self.available:
            raise RuntimeError(f"CUDA backend unavailable: {self.error}")
        cp = self._cp
        payload = dict(job.payload)
        operation = str(job.operation)
        if operation == "prepare_volume":
            value = self.prepare_volume(**payload)
        elif operation == "prepare_axis_prefix":
            axis = int(payload.pop("axis"))
            volume = self.prepare_volume(**payload)
            prefix = cp.cumsum(cp.asarray(volume, dtype=cp.float32), axis=axis, dtype=cp.float32)
            value = {"volume": volume, "prefix": self._to_host_fortran(prefix)}
        elif operation == "prepare_second_derivative":
            axis = int(payload.pop("axis"))
            coordinates = payload.pop("coordinates", None)
            threshold = payload.pop("threshold", 0.0)
            volume = self.prepare_volume(**payload)
            value = {
                "volume": volume,
                "derivative": self.second_derivative(
                    volume,
                    axis=axis,
                    coordinates=coordinates,
                    threshold=threshold,
                ),
            }
        elif operation == "rotate_volume":
            value = self._to_host_fortran(
                self._ndimage.rotate(
                    cp.asarray(payload["data"], dtype=cp.float32),
                    float(payload.get("angle", 0.0)),
                    axes=(0, 1),
                    reshape=False,
                    order=1,
                    mode="constant",
                    cval=0.0,
                    prefilter=True,
                )
            )
        elif operation == "axis_prefix":
            value = self._to_host_fortran(
                cp.cumsum(cp.asarray(payload["data"], dtype=cp.float32), axis=int(payload["axis"]), dtype=cp.float32)
            )
        elif operation == "axis_range_sum":
            value = self.axis_range_sum(**payload)
        elif operation == "second_derivative":
            value = self.second_derivative(**payload)
        elif operation == "preview_downsample":
            source = cp.asarray(payload["data"], dtype=cp.float32)
            stride = _preview_stride(source.shape, payload.get("max_voxels", 2_500_000))
            value = self._to_host_fortran(source[tuple(slice(None, None, stride) for _ in source.shape)])
        elif operation == "denoise_pipeline":
            value = self.denoise_pipeline(
                payload["data"],
                payload.get("methods", ()),
            )
        else:
            raise ValueError(f"Unsupported CUDA compute operation: {operation}")
        return ComputeResult(value=value, backend=self.name, metadata={"memory_budget": self.memory_budget})

    def denoise_pipeline(self, data, methods):
        """Run the exact S-G pipeline on CUDA when CuPy provides it.

        PyWavelets has no compatible CuPy implementation, so mixed or wavelet
        pipelines deliberately raise here and are retried once by the existing
        CPU fallback path.
        """
        from bandscope.processing.denoise_engines import DenoiseEngines

        active_methods = []
        for method_spec in methods:
            method_name, params = DenoiseEngines._parse_method_spec(method_spec)
            if method_name in (None, "None"):
                continue
            if not DenoiseEngines._is_savgol_method(method_name):
                raise RuntimeError(
                    "The selected denoise pipeline is not available on CUDA; using the CPU path."
                )
            active_methods.append((method_name, params))

        try:
            from cupyx.scipy import signal as cupy_signal
        except Exception as exc:
            raise RuntimeError("CuPy Savitzky-Golay support is unavailable.") from exc
        if not hasattr(cupy_signal, "savgol_filter"):
            raise RuntimeError("This CuPy version does not provide savgol_filter.")

        source = np.asarray(data, dtype=np.float32)
        working_bytes = int(source.nbytes) * 3
        if self.memory_budget and working_bytes > self.memory_budget:
            raise MemoryError(
                f"The denoise pipeline needs about {working_bytes / 1024 ** 3:.2f} GiB of CUDA working memory."
            )

        device_data = self._cp.asarray(source, dtype=self._cp.float32)
        for _method_name, params in active_methods:
            axis, window_length, polyorder = DenoiseEngines._validated_savgol_params(
                device_data.shape,
                params.get("window_length", DenoiseEngines.DEFAULT_SG_PARAMS["window_length"]),
                params.get("polyorder", DenoiseEngines.DEFAULT_SG_PARAMS["polyorder"]),
                params.get("smoothing_axis", DenoiseEngines.DEFAULT_SG_PARAMS["smoothing_axis"]),
            )
            device_data = cupy_signal.savgol_filter(
                device_data,
                window_length=window_length,
                polyorder=polyorder,
                axis=axis,
                mode="interp",
            ).astype(self._cp.float32, copy=False)
        # The shared 4D source is consumed in C order.  Avoid the F-order host
        # conversion used by VTK volume jobs, which would otherwise be copied
        # back to C order immediately when the global result is committed.
        return np.ascontiguousarray(self._cp.asnumpy(device_data), dtype=np.float32)

    def prepare_volume(
        self,
        raw_data,
        t_low=0,
        t_up=0,
        angle=0.0,
        preview=False,
        max_voxels=2_500_000,
        scope_bounds=None,
        full_shape=None,
    ):
        cp = self._cp
        raw_data = np.asarray(raw_data, dtype=np.float32)
        target_shape = (
            tuple(int(size) for size in tuple(full_shape)[:3])
            if scope_bounds is not None and full_shape is not None and abs(float(angle)) >= 1e-6
            else tuple(int(size) for size in raw_data.shape[:3])
        )
        volume_bytes = int(np.prod(target_shape, dtype=np.int64) * np.dtype(np.float32).itemsize)
        working_multiplier = 3 if abs(float(angle)) >= 1e-6 else 2
        if self.memory_budget and volume_bytes * working_multiplier > self.memory_budget:
            raise MemoryError(
                f"A {volume_bytes / 1024 ** 3:.2f} GiB volume exceeds the CUDA working-memory budget."
            )
        low, up = _normalized_range(t_low, t_up, raw_data.shape[3])
        interval = raw_data[..., low:up + 1]
        if low == up:
            volume = cp.asarray(raw_data[..., low], dtype=cp.float32)
        elif self.memory_budget and int(interval.nbytes + volume_bytes) > self.memory_budget:
            # Stream one frame at a time so a large 4D interval is never copied to VRAM in full.
            volume = cp.zeros(raw_data.shape[:3], dtype=cp.float32, order="F")
            for frame_index in range(low, up + 1):
                volume += cp.asarray(raw_data[..., frame_index], dtype=cp.float32)
        else:
            volume = cp.sum(cp.asarray(interval), axis=3, dtype=cp.float32)
        if scope_bounds is not None and full_shape is not None and abs(float(angle)) >= 1e-6:
            bounds = tuple(int(value) for value in scope_bounds)
            full_volume = cp.zeros(target_shape, dtype=cp.float32, order="F")
            slices = tuple(
                slice(bounds[2 * axis], bounds[2 * axis + 1] + 1)
                for axis in range(3)
            )
            full_volume[slices] = volume
            volume = full_volume
        if preview:
            stride = _preview_stride(volume.shape, max_voxels)
            volume = volume[::stride, ::stride, ::stride]
        if abs(float(angle)) >= 1e-6:
            volume = self._ndimage.rotate(
                volume,
                float(angle),
                axes=(0, 1),
                reshape=False,
                order=1,
                mode="constant",
                cval=0.0,
                prefilter=True,
            )
        return self._to_host_fortran(volume)

    def axis_range_sum(self, data, axis, low, up):
        cp = self._cp
        source = cp.asarray(data, dtype=cp.float32)
        axis = int(axis)
        low, up = _normalized_range(low, up, source.shape[axis])
        slices = [slice(None)] * source.ndim
        slices[axis] = slice(low, up + 1)
        return self._to_host_fortran(cp.sum(source[tuple(slices)], axis=axis, dtype=cp.float32))

    def second_derivative(self, data, axis, coordinates=None, threshold=0.0):
        cp = self._cp
        source = cp.asarray(data, dtype=cp.float32)
        axis = int(axis)
        coords = cp.arange(source.shape[axis], dtype=cp.float64) if coordinates is None else cp.asarray(coordinates, dtype=cp.float64)
        first = cp.gradient(source, coords, axis=axis, edge_order=2)
        result = -cp.gradient(first, coords, axis=axis, edge_order=2)
        result = cp.where(result < float(threshold), cp.float32(0), result)
        return self._to_host_fortran(result.astype(cp.float32, copy=False))

    def free_unused_memory(self):
        if not self.available:
            return
        self._cp.get_default_memory_pool().free_all_blocks()
        self._cp.get_default_pinned_memory_pool().free_all_blocks()

    def _to_host_fortran(self, array):
        cp = self._cp
        try:
            owner = cp.cuda.alloc_pinned_memory(int(array.nbytes))
            pinned = np.frombuffer(owner, dtype=array.dtype, count=array.size).reshape(array.shape, order="C")
            cp.asnumpy(array, out=pinned)
            # A strided device-to-host copy into an F-order destination makes
            # CuPy load cuBLAS.  Keep the transfer pinned and perform the cheap
            # layout conversion on the host so ndimage-only installations need
            # only cudart + NVRTC.
            return np.asfortranarray(pinned)
        except Exception:
            return np.asfortranarray(cp.asnumpy(array))


class BackendManager:
    MODES = ("Auto", "CPU", "NVIDIA GPU")

    def __init__(
        self,
        mode="Auto",
        *,
        cpu_backend=None,
        gpu_backend=None,
        budget: Optional[ResourceBudget] = None,
    ):
        self.cpu = cpu_backend or CpuComputeBackend()
        self.gpu = gpu_backend if gpu_backend is not None else CupyComputeBackend()
        self.resource_budget = budget if isinstance(budget, ResourceBudget) else DEFAULT_RESOURCE_BUDGET
        self.set_mode(mode)
        self.last_fallback_error: Optional[str] = None
        # ROI 去噪与卷准备可能来自不同线程；GPU 上下文不是线程隔离的，
        # 串行执行避免两个任务同时抢显存/上下文。
        self._execute_lock = threading.RLock()

    @property
    def gpu_available(self):
        return bool(self.gpu is not None and self.gpu.available)

    def set_mode(self, mode):
        mode = str(mode)
        if mode not in self.MODES:
            mode = "Auto"
        if mode == "NVIDIA GPU" and not self.gpu_available:
            mode = "CPU"
        self.mode = mode
        return self.mode

    def selected_backend_name(self):
        if self.mode == "NVIDIA GPU" or (self.mode == "Auto" and self.gpu_available):
            return "NVIDIA GPU"
        return "CPU"

    def execute(self, job):
        with self._execute_lock:
            return self._execute_unlocked(job)

    def _execute_unlocked(self, job):
        use_gpu = self.mode == "NVIDIA GPU" or (self.mode == "Auto" and self.gpu_available)
        if use_gpu:
            try:
                self.last_fallback_error = None
                return self.gpu.execute(job)
            except Exception as exc:
                self.last_fallback_error = str(exc)
                try:
                    self.gpu.free_unused_memory()
                except Exception:
                    pass
        result = self.cpu.execute(job)
        if self.last_fallback_error:
            result.metadata["gpu_fallback_error"] = self.last_fallback_error
        return result

    def clear_caches(self):
        if self.gpu is not None:
            try:
                self.gpu.free_unused_memory()
            except Exception:
                pass
