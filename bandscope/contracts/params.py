# -*- coding: utf-8 -*-
"""与界面无关的参数契约、声明式字段描述、校验与迁移协议。

纯数据模块：零 Qt/VTK 导入，导入无副作用。
自动表单生成器、插件自定义编辑器、配方恢复与 Agent 工具调用共用同一套
``ParameterSchema`` 校验与规范化逻辑，确保相同配置在不同入口产生完全一致的参数。
"""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

VALID_FIELD_KINDS: Tuple[str, ...] = (
    "float",
    "int",
    "bool",
    "choice",
    "string",
    "range",
    "json",
)


@dataclass(frozen=True)
class ParameterFieldSpec:
    """单个参数的声明式描述（可供自动表单、校验器与 Agent JSON Schema 复用）。"""

    key: str
    label: str
    kind: str  # float | int | bool | choice | string | range | json
    default: Any = None
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    step: Optional[float] = None
    odd: bool = False
    options: Tuple[Tuple[str, Any], ...] = ()
    hint: str = ""
    unit: str = ""
    required: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip():
            raise ValueError("ParameterFieldSpec.key 必须是非空字符串")
        if self.kind not in VALID_FIELD_KINDS:
            raise ValueError(f"不支持的参数类型 {self.kind!r}，可选：{VALID_FIELD_KINDS}")

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "default": copy.deepcopy(self.default),
            "hint": self.hint,
            "unit": self.unit,
            "required": self.required,
        }
        if self.min_value is not None:
            data["min"] = self.min_value
        if self.max_value is not None:
            data["max"] = self.max_value
        if self.step is not None:
            data["step"] = self.step
        if self.odd:
            data["odd"] = True
        if self.options:
            data["options"] = [[str(lbl), val] for lbl, val in self.options]
        return data

    def to_json_schema(self) -> Dict[str, Any]:
        if self.kind == "float":
            schema: Dict[str, Any] = {"type": "number"}
            if self.min_value is not None:
                schema["minimum"] = float(self.min_value)
            if self.max_value is not None:
                schema["maximum"] = float(self.max_value)
        elif self.kind == "int":
            schema = {"type": "integer"}
            if self.min_value is not None:
                schema["minimum"] = int(self.min_value)
            if self.max_value is not None:
                schema["maximum"] = int(self.max_value)
        elif self.kind == "bool":
            schema = {"type": "boolean"}
        elif self.kind == "choice":
            values = [val for _, val in self.options]
            schema = {"enum": values}
        elif self.kind == "range":
            schema = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}
        elif self.kind == "json":
            schema = {"type": "object", "free": True}
        else:
            schema = {"type": "string"}
        if self.hint:
            schema["description"] = self.hint
        if self.default is not None:
            schema["default"] = copy.deepcopy(self.default)
        return schema


@dataclass(frozen=True)
class ParameterValidationResult:
    """无界面参数校验结果。"""

    ok: bool
    params: Dict[str, Any] = field(default_factory=dict)
    errors: Tuple[str, ...] = ()
    migrated_from: Optional[str] = None

    @property
    def error_message(self) -> str:
        return "；".join(self.errors)


def _coerce_field(spec: ParameterFieldSpec, raw: Any) -> Tuple[Any, Optional[str]]:
    if raw is None:
        if spec.default is not None:
            return copy.deepcopy(spec.default), None
        if not spec.required:
            return None, None
        return None, f"参数 {spec.label}({spec.key}) 不能为空"

    if spec.kind == "float":
        if isinstance(raw, bool):
            return None, f"参数 {spec.label}({spec.key}) 必须是数值"
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return None, f"参数 {spec.label}({spec.key}) 必须是数值，收到 {raw!r}"
        if not math.isfinite(val):
            return None, f"参数 {spec.label}({spec.key}) 必须是有限数值"
        if spec.min_value is not None and val < float(spec.min_value):
            return None, f"参数 {spec.label}({spec.key}) 不能小于 {spec.min_value:g}"
        if spec.max_value is not None and val > float(spec.max_value):
            return None, f"参数 {spec.label}({spec.key}) 不能大于 {spec.max_value:g}"
        return val, None

    if spec.kind == "int":
        if isinstance(raw, bool):
            return None, f"参数 {spec.label}({spec.key}) 必须是整数"
        try:
            if isinstance(raw, float) and not raw.is_integer():
                return None, f"参数 {spec.label}({spec.key}) 必须是整数，收到 {raw!r}"
            val_int = int(raw)
        except (TypeError, ValueError):
            return None, f"参数 {spec.label}({spec.key}) 必须是整数，收到 {raw!r}"
        if spec.min_value is not None and val_int < int(spec.min_value):
            return None, f"参数 {spec.label}({spec.key}) 不能小于 {int(spec.min_value)}"
        if spec.max_value is not None and val_int > int(spec.max_value):
            return None, f"参数 {spec.label}({spec.key}) 不能大于 {int(spec.max_value)}"
        if spec.odd and val_int % 2 == 0:
            return None, f"参数 {spec.label}({spec.key}) 必须是奇数，收到 {val_int}"
        return val_int, None

    if spec.kind == "bool":
        if not isinstance(raw, bool):
            return None, f"参数 {spec.label}({spec.key}) 必须是布尔值"
        return bool(raw), None

    if spec.kind == "choice":
        allowed = [val for _, val in spec.options]
        if raw in allowed:
            return raw, None
        # 允许按显示标签匹配
        for label, val in spec.options:
            if str(raw) == str(label) or str(raw) == str(val):
                return val, None
        return None, f"参数 {spec.label}({spec.key}) 取值 {raw!r} 不在允许选项 {allowed!r} 中"

    if spec.kind == "range":
        if not isinstance(raw, (list, tuple)) or len(raw) != 2:
            return None, f"参数 {spec.label}({spec.key}) 必须是长度为 2 的区间"
        try:
            lo, hi = float(raw[0]), float(raw[1])
        except (TypeError, ValueError):
            return None, f"参数 {spec.label}({spec.key}) 区间端点必须是数值"
        if not (math.isfinite(lo) and math.isfinite(hi)):
            return None, f"参数 {spec.label}({spec.key}) 区间端点必须是有限数值"
        if lo > hi:
            lo, hi = hi, lo
        if spec.min_value is not None and lo < float(spec.min_value):
            return None, f"参数 {spec.label}({spec.key}) 下限不能小于 {spec.min_value:g}"
        if spec.max_value is not None and hi > float(spec.max_value):
            return None, f"参数 {spec.label}({spec.key}) 上限不能大于 {spec.max_value:g}"
        return [lo, hi], None

    if spec.kind == "json":
        if not isinstance(raw, (Mapping, list, tuple, str, int, float, bool)):
            return None, f"参数 {spec.label}({spec.key}) 必须是 JSON 兼容值"
        return copy.deepcopy(raw), None

    # string
    if not isinstance(raw, str):
        return str(raw), None
    return raw, None


@dataclass(frozen=True)
class ParameterSchema:
    """一组参数的无界面校验、默认值、跨字段约束与版本迁移契约。"""

    param_version: str = "1"
    fields: Tuple[ParameterFieldSpec, ...] = ()
    validator: Optional[Callable[[Mapping[str, Any], Optional[Tuple[int, ...]]], Mapping[str, Any]]] = None
    migrator: Optional[Callable[[Mapping[str, Any], str], Mapping[str, Any]]] = None
    allow_extra_keys: bool = False

    def defaults(self) -> Dict[str, Any]:
        return {item.key: copy.deepcopy(item.default) for item in self.fields}

    def validate(
        self,
        raw_params: Optional[Mapping[str, Any]] = None,
        *,
        data_shape: Optional[Tuple[int, ...]] = None,
        source_version: Optional[str] = None,
    ) -> ParameterValidationResult:
        if raw_params is None:
            working: Dict[str, Any] = {}
        elif isinstance(raw_params, Mapping):
            working = copy.deepcopy(dict(raw_params))
        else:
            return ParameterValidationResult(ok=False, errors=("参数必须是键值映射",))

        migrated_from: Optional[str] = None
        if (
            source_version is not None
            and str(source_version).strip()
            and str(source_version).strip() != str(self.param_version).strip()
            and self.migrator is not None
        ):
            try:
                migrated = self.migrator(working, str(source_version).strip())
                if not isinstance(migrated, Mapping):
                    return ParameterValidationResult(ok=False, errors=("参数迁移器未返回键值映射",))
                working = copy.deepcopy(dict(migrated))
                migrated_from = str(source_version).strip()
            except Exception as exc:
                return ParameterValidationResult(ok=False, errors=(f"参数版本迁移失败：{exc}",))

        errors: List[str] = []
        canonical: Dict[str, Any] = {}
        known_keys = {item.key for item in self.fields}

        if not self.allow_extra_keys and self.fields:
            unknown = sorted(str(k) for k in working if k not in known_keys)
            if unknown:
                errors.append(f"包含未知参数字段：{', '.join(unknown)}")

        for item in self.fields:
            raw_val = working.get(item.key, copy.deepcopy(item.default))
            coerced, err = _coerce_field(item, raw_val)
            if err is not None:
                errors.append(err)
            else:
                canonical[item.key] = coerced

        if self.allow_extra_keys or not self.fields:
            for k, v in working.items():
                if k not in canonical:
                    canonical[str(k)] = copy.deepcopy(v)

        if errors:
            return ParameterValidationResult(ok=False, params=canonical, errors=tuple(errors), migrated_from=migrated_from)

        if self.validator is not None:
            try:
                checked = self.validator(canonical, data_shape)
                if isinstance(checked, Mapping):
                    canonical = copy.deepcopy(dict(checked))
            except Exception as exc:
                return ParameterValidationResult(
                    ok=False, params=canonical, errors=(str(exc),), migrated_from=migrated_from
                )

        return ParameterValidationResult(ok=True, params=canonical, errors=(), migrated_from=migrated_from)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "param_version": self.param_version,
            "fields": [item.to_dict() for item in self.fields],
            "allow_extra_keys": self.allow_extra_keys,
        }

    def to_json_schema(self) -> Dict[str, Any]:
        props = {item.key: item.to_json_schema() for item in self.fields}
        req = [item.key for item in self.fields if item.required and item.default is None]
        schema: Dict[str, Any] = {
            "type": "object",
            "properties": props,
            "required": req,
        }
        if self.allow_extra_keys or not self.fields:
            schema["free"] = True
        return schema


__all__ = [
    "ParameterFieldSpec",
    "ParameterSchema",
    "ParameterValidationResult",
    "VALID_FIELD_KINDS",
]
