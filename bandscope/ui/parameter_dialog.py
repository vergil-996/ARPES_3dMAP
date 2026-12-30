"""按公开参数契约编辑外部算法的参数，提交时仍由业务提供者执行最终校验。"""
from __future__ import annotations

import json

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
)

from bandscope.contracts.params import ParameterSchema


def edit_parameters(title, schema, values):
    """返回校验后的参数，取消返回 None。没有字段时沿用调用方参数。"""
    if not isinstance(schema, ParameterSchema) or not schema.fields:
        return dict(values)
    dialog = QDialog()
    dialog.setWindowTitle(title)
    form = QFormLayout(dialog)
    controls = {}
    for field in schema.fields:
        value = values.get(field.key, field.default)
        if field.kind == "choice":
            control = QComboBox()
            for label, option in field.options:
                control.addItem(label, option)
            control.setCurrentIndex(control.findData(value))
        elif field.kind == "bool":
            control = QCheckBox()
            control.setChecked(bool(value))
        else:
            control = QLineEdit()
            if value is not None:
                control.setText(json.dumps(value, ensure_ascii=False)
                                if field.kind in ("json", "range") else str(value))
        control.setObjectName(field.key)
        control.setToolTip(field.hint or "")
        controls[field.key] = control
        label = QLabel(f"{field.label or field.key}  {field.unit}".rstrip())
        label.setTextFormat(Qt.PlainText)
        form.addRow(label, control)
    error = QLabel()
    error.setTextFormat(Qt.PlainText)
    error.setWordWrap(True)
    form.addRow(error)
    buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
    buttons.rejected.connect(dialog.reject)
    form.addRow(buttons)
    result = {}

    def accept():
        edits = dict(values)
        for field in schema.fields:
            control = controls[field.key]
            if field.kind == "choice":
                edits[field.key] = control.currentData()
            elif field.kind == "bool":
                edits[field.key] = control.isChecked()
            else:
                text = control.text().strip()
                if not text and field.default is None and not field.required:
                    edits.pop(field.key, None)
                    continue
                try:
                    edits[field.key] = json.loads(text) if field.kind in ("range", "json") else text
                except ValueError:
                    error.setText(f"请检查“{field.label}”的格式。")
                    return
        validation = schema.validate(edits)
        if not validation.ok:
            error.setText(validation.error_message)
            return
        result.update(validation.params)
        dialog.accept()

    buttons.accepted.connect(accept)
    return result if dialog.exec_() == QDialog.Accepted else None
