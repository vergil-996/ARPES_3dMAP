# -*- coding: utf-8 -*-
"""工作区新增槽位和挂载渲染面的内存预估，不触发数据捕获或渲染。"""
from __future__ import annotations

import ctypes
import math
import os
from typing import Any, Mapping, Optional


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("load", ctypes.c_uint32),
        ("total_phys", ctypes.c_uint64),
        ("avail_phys", ctypes.c_uint64),
        ("total_page_file", ctypes.c_uint64),
        ("avail_page_file", ctypes.c_uint64),
        ("total_virtual", ctypes.c_uint64),
        ("avail_virtual", ctypes.c_uint64),
        ("avail_extended_virtual", ctypes.c_uint64),
    ]


def _available_memory_bytes() -> Optional[int]:
    """取当前可用量；不支持探测的平台仍允许尝试挂载，由画布报告实际失败。"""
    try:
        if os.name == "nt":
            status = _MemoryStatus()
            status.length = ctypes.sizeof(status)
            # 按名称索引取得独立函数对象，避免复用其他模块通过属性访问缓存的指针签名。
            query = ctypes.windll.kernel32["GlobalMemoryStatusEx"]
            query.argtypes = (ctypes.POINTER(_MemoryStatus),)
            query.restype = ctypes.c_int
            if query(ctypes.byref(status)):
                return min(status.avail_phys, status.avail_page_file, status.avail_virtual)
        else:
            pages = os.sysconf("SC_AVPHYS_PAGES")
            size = os.sysconf("SC_PAGE_SIZE")
            if pages >= 0 and size > 0:
                return pages * size
    except (OSError, AttributeError, ValueError):
        pass
    return None


def admit_view(request: Mapping[str, Any]) -> bool:
    """按可用内存、并发挂载和重绘开销预留余量，随资源释放即时重估。"""
    available = _available_memory_bytes()
    if available is None:
        return True
    mib = 1024 * 1024
    # 留出事件循环和系统余量、各槽位缓存、现有画布重绘缓冲和在途首帧。
    reserve = (128 + request["view_count"] + 8 * request["controller_count"]
               + 64 * request["mounting_count"]) * mib
    kind = request["surface_kind"]
    cost = {"empty": 1, "1d": 16, "2d": 32, "3d": 128}.get(kind, 16) * mib
    if kind == "3d" and request["source_shape"]:
        # 一帧体数据的 float32 工作副本和上传暂存区，不重复计入整份时间序列。
        cost += 8 * math.prod(request["source_shape"][:3])
    return available >= reserve + cost
