"""Lazy read-only chunk reader for raw source volumes.

Chunking is only allowed along spatial or energy axes (``X``, ``Y``, ``E``).
The scan axis ``T`` is never split: every block always carries all frames.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Dict, Iterator, List, Optional, Tuple

import numpy as np

from bandscope.builtin.data.cancellation import check_cancelled
from bandscope.contracts.compute import NumericBlock
from bandscope.contracts.data import as_readonly
from bandscope.contracts.errors import ContractError, ErrorCode

_CHUNKABLE_AXES: Tuple[str, ...] = ("X", "Y", "E")
_SCAN_AXIS_ALIASES = ("T", "DELAY", "TIME", "SCAN", "SCAN_AXIS")


class _BlockSequence(Sequence):
    """Lazily materialised block windows over one read-only raw array."""

    def __init__(self, array, role, axis_index, length, size, overlap, coords, cancel):
        self._array = array
        self._role = role
        self._axis_index = int(axis_index)
        self._length = int(length)
        self._size = int(size)
        self._overlap = int(overlap)
        self._step = int(size) - int(overlap)
        self._coords = coords
        self._cancel = cancel

    def __len__(self) -> int:
        if self._length <= 0:
            return 0
        if self._length <= self._size:
            return 1
        span = self._length - self._size
        return 1 + (span + self._step - 1) // self._step

    def _bounds(self, index: int) -> Tuple[int, int]:
        if index < 0:
            index += len(self)
        if index < 0 or index >= len(self):
            raise IndexError(index)
        start = index * self._step
        stop_exclusive = min(start + self._size, self._length)
        return int(start), int(stop_exclusive - 1)

    def _make(self, index: int) -> NumericBlock:
        check_cancelled(self._cancel)
        start, stop = self._bounds(index)
        slices = [slice(None)] * self._array.ndim
        slices[self._axis_index] = slice(start, stop + 1)
        block = as_readonly(self._array[tuple(slices)])
        coords = None
        if self._coords is not None:
            coords = as_readonly(np.asarray(self._coords)[start:stop + 1])
        return NumericBlock(axis=self._role, start=start, stop=stop, array=block, coords=coords)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self._make(i) for i in range(*index.indices(len(self)))]
        return self._make(int(index))

    def __iter__(self) -> Iterator[NumericBlock]:
        for index in range(len(self)):
            yield self._make(index)


class ArrayBlockSource:
    """``BlockSource`` over a full read-only raw volume (3D static or 4D scan)."""

    def __init__(
        self,
        array,
        *,
        coords_by_role: Optional[Mapping[str, Any]] = None,
        axis_roles: Tuple[str, ...] = _CHUNKABLE_AXES,
    ) -> None:
        self._array = as_readonly(np.asarray(array))
        self._coords = {
            str(key): as_readonly(np.asarray(value))
            for key, value in (coords_by_role or {}).items()
        }
        self._roles = tuple(str(role) for role in axis_roles)

    @property
    def array(self) -> np.ndarray:
        return self._array

    def blocks(self, axis: str, size: int, overlap: int = 0, cancel=None) -> Sequence[NumericBlock]:
        check_cancelled(cancel)
        if not isinstance(axis, str):
            raise ContractError(ErrorCode.INVALID_PARAMS, "分块轴必须是轴角色名字符串（X/Y/E）。")
        name = axis.strip().upper()
        if name in _SCAN_AXIS_ALIASES:
            raise ContractError(
                ErrorCode.INVALID_PARAMS,
                "沿扫描轴 T 永不切分；分块只支持空间轴或能量轴 X/Y/E。",
            )
        if name not in _CHUNKABLE_AXES or name not in self._roles:
            raise ContractError(
                ErrorCode.INVALID_PARAMS,
                f"不支持的分块轴：{axis}（仅支持 X/Y/E）。",
            )
        if isinstance(size, bool) or not isinstance(size, (int, np.integer)):
            raise ContractError(ErrorCode.INVALID_PARAMS, "分块大小 size 必须是正整数。")
        size = int(size)
        if size < 1:
            raise ContractError(ErrorCode.INVALID_PARAMS, "分块大小 size 必须大于等于 1。")
        if isinstance(overlap, bool) or not isinstance(overlap, (int, np.integer)):
            raise ContractError(ErrorCode.INVALID_PARAMS, "分块重叠 overlap 必须是整数。")
        overlap = int(overlap)
        if overlap < 0 or overlap >= size:
            raise ContractError(
                ErrorCode.INVALID_PARAMS,
                "分块重叠 overlap 必须满足 0 <= overlap < size。",
            )
        axis_index = self._roles.index(name)
        if axis_index >= self._array.ndim:
            raise ContractError(ErrorCode.INVALID_PARAMS, f"数据体没有轴 {name}。")
        length = int(self._array.shape[axis_index])
        coords = self._coords.get(name)
        if coords is not None and int(coords.size) != length:
            raise ContractError(
                ErrorCode.INVALID_PARAMS,
                f"轴 {name} 的坐标长度与数据体不一致。",
            )
        return _BlockSequence(
            self._array,
            name,
            axis_index,
            length,
            size,
            overlap,
            coords,
            cancel,
        )
