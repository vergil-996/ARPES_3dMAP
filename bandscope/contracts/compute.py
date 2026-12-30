# -*- coding: utf-8 -*-
"""后台计算、取消、进度与资源预算契约。

纯数据模块：零 Qt/VTK 导入，导入无副作用。所有数值算法在无 CUDA 环境必须可回退 CPU。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Optional, Protocol, Tuple

import numpy as np

#: 输入/输出体积估算上限。
MAX_VOLUME_BYTES = 512 * 1024 * 1024

#: 单条 1D 曲线点数上限。
MAX_CURVE_POINTS = 200_000

#: 曲线组条数上限。
MAX_CURVES_PER_GROUP = 12

#: 2D 网格单元格上限。
MAX_MAP2D_CELLS = 4_000_000


class TaskState(str, Enum):
    """后台任务状态。"""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"


@dataclass(frozen=True)
class ResourceBudget:
    """统一资源预算。超限必须在物化前返回 ``resource_limit``。"""

    max_bytes: int = MAX_VOLUME_BYTES
    max_curve_points: int = MAX_CURVE_POINTS
    max_curves: int = MAX_CURVES_PER_GROUP
    max_map2d_cells: int = MAX_MAP2D_CELLS


DEFAULT_RESOURCE_BUDGET = ResourceBudget()


@dataclass(frozen=True)
class NumericBlock:
    """惰性分块读取返回的一个数据块。

    沿扫描轴 ``T`` 永不切分；``axis`` 只能是空间轴或能量轴。
    """

    axis: str
    start: int
    stop: int
    array: np.ndarray
    coords: Optional[np.ndarray] = None


class CancelToken(Protocol):
    """协作式取消令牌。算法在循环与分块边界调用 ``raise_if_cancelled()`。"""

    @property
    def cancelled(self) -> bool:
        ...

    def cancel(self) -> None:
        ...

    def raise_if_cancelled(self) -> None:
        ...


#: 进度回调：``progress(fraction, message)``，``fraction`` 取值 0.0–1.0。
ProgressCallback = Callable[[float, str], None]


class TaskHandle(Protocol):
    """``IComputeService.submit_task`` 返回的任务句柄。

    数据代次变化、页面删除、插件实例替换或卸载时，内核自动请求取消并丢弃所有
    迟到结果；调用方不得在任务失败后写回界面。
    """

    task_id: str

    def cancel(self) -> None:
        ...

    def done(self) -> bool:
        ...

    def state(self) -> TaskState:
        ...

    def progress(self) -> Tuple[float, str]:
        """当前进度和说明。进度达到 1 仍应通过 result() 确认成功。"""
        ...

    def result(self, *, timeout: Optional[float] = None) -> Any:
        ...
