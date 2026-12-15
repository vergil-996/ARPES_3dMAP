"""NPZ / MAT file loading into :class:`SourceCore`.

Mirrors the inference pipeline of the legacy host loader using only shared pure
libraries, without QObject signals or the legacy application package.  A failed
load never mutates existing sources; MAT files are converted into a private
temporary NPZ that the service removes when the source is unloaded.
"""
from __future__ import annotations

import contextlib
import io
import shutil
import tempfile
from pathlib import Path
from typing import Dict, Tuple

import numpy as np

from bandscope.builtin.data.model import DataError, SourceCore
from bandscope.core.axis_assignment import (
    ROLES,
    coordinate_candidate_unit,
    infer_assignment,
    numeric_coordinate_candidates,
)


def load_npz_core(path) -> SourceCore:
    target = Path(str(path))
    if not target.is_file():
        raise DataError("input_unavailable", f"数据文件不存在：{target}")
    try:
        with np.load(str(target), allow_pickle=False) as archive:
            arrays: Dict[str, np.ndarray] = {}
            for key in archive.files:
                try:
                    arrays[key] = archive[key]
                except (KeyError, ValueError):
                    continue
            main_key = None
            for ndim in (4, 3):
                main_key = next(
                    (key for key, value in arrays.items() if getattr(value, "ndim", None) == ndim),
                    None,
                )
                if main_key is not None:
                    break
            if main_key is None:
                raise DataError("input_unavailable", "文件内未找到 3 维或 4 维数据矩阵。")
            raw = arrays[main_key]
            variables = {key: value for key, value in arrays.items() if key != main_key}
            candidates = numeric_coordinate_candidates(variables)
            automatic = infer_assignment(main_key, raw, variables)
            candidate_units = {
                role: {
                    key: coordinate_candidate_unit(variables, key, role, automatic.scan_kind)
                    for key in candidates
                }
                for role in ROLES
            }
            return SourceCore.apply_assignment(
                raw,
                automatic,
                candidates=candidates,
                automatic=automatic,
                candidate_units=candidate_units,
            )
    except DataError:
        raise
    except Exception as exc:
        raise DataError("input_unavailable", f"无法读取 NPZ 数据文件：{exc}") from exc


def load_mat_core(path) -> Tuple[SourceCore, Path]:
    target = Path(str(path))
    if not target.is_file():
        raise DataError("input_unavailable", f"数据文件不存在：{target}")
    try:
        work_directory = Path(tempfile.mkdtemp(prefix="bandscope-mat-"))
    except OSError as exc:
        raise DataError("input_unavailable", f"无法创建 MAT 转换临时目录：{exc}") from exc
    converted = work_directory / (target.stem + ".npz")
    try:
        try:
            from bandscope.core import data_trans
        except Exception as exc:
            raise DataError("input_unavailable", f"MAT 转换模块不可用：{exc}") from exc
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                data_trans.convert(str(target), str(converted))
        except Exception as exc:
            raise DataError("input_unavailable", f"无法转换 MAT 数据文件：{exc}") from exc
        if not converted.is_file():
            raise DataError("input_unavailable", "MAT 转换未生成 NPZ 文件。")
        return load_npz_core(converted), converted
    except Exception:
        shutil.rmtree(work_directory, ignore_errors=True)
        raise
