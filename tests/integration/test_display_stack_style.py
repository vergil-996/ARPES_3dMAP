# -*- coding: utf-8 -*-
"""渲染栈样式：底色必须透明、不带圆角。

圆角与描边由单元格（以及压在原生三维画布上面的描边浮窗）画；栈若铺一层直角
底色，会把下面那一圈描边的弧线盖掉，画布四角又变回直角。主题切换会重新铺
这层样式，所以样式只能从这个函数出。
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from bandscope.app.view_surfaces_host import display_stack_qss


class DisplayStackStyleTests(unittest.TestCase):
    def test_stack_is_transparent_and_has_no_radius(self):
        qss = display_stack_qss()

        self.assertIn("display_stack", qss)
        self.assertIn("transparent", qss)
        self.assertNotIn("background-color", qss)
        self.assertNotIn("border-radius", qss)


if __name__ == "__main__":
    unittest.main()
