"""公共参数表单的离屏交互。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QLabel, QLineEdit,
)

from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema
from bandscope.ui.parameter_dialog import edit_parameters


class ParameterDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_edit_validate_without_closing_and_preserve_initial_values(self):
        schema = ParameterSchema(fields=(
            ParameterFieldSpec("gain", "增益", "float", default=1., min_value=.25, max_value=4.),
            ParameterFieldSpec("count", "点数", "int", default=3, odd=True),
            ParameterFieldSpec("invert", "倒序", "bool", default=False),
            ParameterFieldSpec("mode", "口径", "choice", default="avg", options=(("平均", "avg"), ("总和", "sum"))),
            ParameterFieldSpec("window", "能量窗", "range", default=[1., 2.], unit="eV"),
            ParameterFieldSpec("custom", "选项", "json", default={"a": 1}),
            ParameterFieldSpec("tag", "标记", "string", required=False),
        ))
        original = {"gain": 2., "invert": True}

        def operate(dialog):
            button = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Ok)
            gain = dialog.findChild(QLineEdit, "gain")
            self.assertEqual(gain.text(), "2.0")
            self.assertTrue(dialog.findChild(QCheckBox, "invert").isChecked())
            self.assertTrue(any("eV" in label.text() for label in dialog.findChildren(QLabel)))
            gain.setText("5")
            button.click()
            self.assertEqual(dialog.result(), QDialog.Rejected)
            self.assertTrue(any("不能大于" in label.text() for label in dialog.findChildren(QLabel)))
            gain.setText("3.5")
            dialog.findChild(QLineEdit, "count").setText("5")
            dialog.findChild(QCheckBox, "invert").setChecked(False)
            dialog.findChild(QComboBox, "mode").setCurrentIndex(1)
            dialog.findChild(QLineEdit, "window").setText("[3, -1]")
            custom = dialog.findChild(QLineEdit, "custom")
            custom.setText("{")
            button.click()
            self.assertEqual(dialog.result(), QDialog.Rejected)
            custom.setText('{"enabled":true}')
            button.click()
            return dialog.result()

        with patch.object(QDialog, "exec_", operate):
            edited = edit_parameters("参数", schema, original)
        self.assertEqual(edited, {"gain": 3.5, "count": 5, "invert": False, "mode": "sum",
                                  "window": [-1., 3.], "custom": {"enabled": True}, "tag": None})
        self.assertEqual(original, {"gain": 2., "invert": True})

    def test_cancel_and_no_schema(self):
        initial = {"a": 3}
        schema = ParameterSchema(fields=(ParameterFieldSpec("a", "增益", "int"),))
        with patch.object(QDialog, "exec_", return_value=QDialog.Rejected) as show:
            self.assertIsNone(edit_parameters("取消", schema, initial))
            self.assertEqual(edit_parameters("无参数", ParameterSchema(), initial), initial)
            self.assertEqual(edit_parameters("未声明", None, initial), initial)
            show.assert_called_once()
