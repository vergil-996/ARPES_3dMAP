# -*- coding: utf-8 -*-
"""单个插件的设置对话框：插件自己的设置面板 + 宿主提供的通用操作。

面板由插件提供（``Plugin.create_settings_panel``），宿主只负责挂载、显隐与控件
生命周期；「保存为新建默认值」与「应用到当前结果页」都由这里发起，不识别具体
插件。同一插件同时只开一个对话框；关闭时释放面板，未保存的改动随之丢弃，下次
打开按已保存的默认值重建。设置窗口关闭时由 ``PluginManagerPanel.shutdown()``
统一关闭并释放。

面板放在滚动区里：插件面板里的换行文字高度取决于最终宽度，窗口放不下时滚动
而不是裁切；首次显示后再按实际宽度把窗口撑到能完整显示。
"""
from __future__ import annotations

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QGuiApplication
from PyQt5.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme

#: 窗口属于已被替换的旧实例时的统一说明。
STALE_TEXT = "此设置窗口属于已被替换的旧实例，操作已忽略；请重新打开设置。"

#: 「保存为新建默认值」成功后的统一说明；不绑定具体插件的结果页类型。
SAVED_TEXT = (
    "已保存为默认值（按插件 ID 写入本机设置）；之后新建的页面立即使用它，"
    "已打开的页面保留各自参数。"
)


class PluginSettingsDialog(QDialog):
    """一个插件一份设置对话框：插件面板 + 宿主操作行 + 状态行。

    ``panel`` 由宿主在打开前创建（先按已保存默认值复位插件状态再构建）；
    ``derived`` 决定是否显示「应用到当前结果页」——只有派生结果插件才有
    「当前结果页」可以提交参数。
    """

    def __init__(self, owner, session, plugin_id, *, panel, title="", derived=False):
        super().__init__(owner if isinstance(owner, QWidget) else None)
        self._owner = owner
        self.session = session
        self.plugin_id = str(plugin_id)
        self._panel = panel
        self._scroll = None
        self._released = False
        self._fitted = False
        self.setModal(False)
        self.setStyleSheet(f"QLabel {{ color: {theme.TEXT_1}; background: transparent; }}")
        label = str(title or self.plugin_id)
        self.setWindowTitle(f"插件设置 — {label}（{self.plugin_id}）")
        self._build_ui(label, bool(derived))
        register = getattr(session, "register_settings_dialog", None)
        if callable(register):
            try:
                register(self)
            except Exception:
                pass

    # ------------------------------------------------------------------ UI
    def _build_ui(self, label, derived):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        heading = QLabel(f"{label}（{self.plugin_id}）", self)
        heading.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 13px; font-weight: 600;")
        layout.addWidget(heading)
        if self._panel is not None:
            self._scroll = QScrollArea(self)
            self._scroll.setWidgetResizable(True)
            self._scroll.setFrameShape(QFrame.NoFrame)
            # 滚动区视口默认用系统底色：显式透明，深色主题下不会出现一块浅色。
            self._scroll.setStyleSheet(
                "QScrollArea { background: transparent; border: none; }"
                "QScrollArea > QWidget > QWidget { background: transparent; }"
            )
            self._scroll.setWidget(self._panel)
            layout.addWidget(self._scroll, 1)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_save = self._button("保存为新建默认值", "primary", self.on_save)
        row.addWidget(self.btn_save)
        self.btn_apply = None
        if derived:
            self.btn_apply = self._button("应用到当前结果页", "secondary", self.on_apply)
            row.addWidget(self.btn_apply)
        row.addStretch(1)
        self.btn_close = self._button("关闭", "secondary", self.close)
        row.addWidget(self.btn_close)
        layout.addLayout(row)

        self.status = QLabel("", self)
        self.status.setWordWrap(True)
        self.status.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        layout.addWidget(self.status)

    def _button(self, text, kind, slot):
        button = QPushButton(text, self)
        button.setCursor(Qt.PointingHandCursor)
        button.setMinimumHeight(32)
        theme.style_push_button(button, kind)
        button.clicked.connect(slot)
        return button

    # ------------------------------------------------------------------ 尺寸
    def showEvent(self, event):
        super().showEvent(event)
        if self._fitted:
            return
        self._fitted = True
        self._fit_to_panel()

    def _fit_to_panel(self):
        """首次显示后按面板实际宽度把窗口撑到能完整显示换行文字。"""
        panel = self._panel
        if panel is None:
            return
        self.adjustSize()
        for _ in range(3):
            before = self.height()
            self._grow_to_fit(panel)
            if self.height() == before:
                return

    def _grow_to_fit(self, widget):
        """窗口加高到能完整显示 ``widget`` 的换行内容；受屏幕可用高度限制。"""
        if widget is None or not widget.hasHeightForWidth():
            return
        extra = widget.heightForWidth(widget.width()) - widget.height()
        if extra <= 0:
            return
        target = self.height() + extra
        limit = self._height_limit()
        if limit and target > limit:
            target = max(limit, self.minimumHeight())
        self.resize(self.width(), target)

    @staticmethod
    def _height_limit():
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return 0
        return max(0, screen.availableGeometry().height() - 24)

    # ------------------------------------------------------------------ 操作
    def set_status(self, text):
        self.status.setText(str(text))
        if self.isVisible():
            self._grow_to_fit(self.status)

    def _owned(self) -> bool:
        """这个窗口的面板是不是仍登记在宿主名下（被替换的旧实例窗口不再能操作）。"""
        check = getattr(self.session, "settings_panel_is_current", None)
        if not callable(check):
            return True
        try:
            return bool(check(self.plugin_id, self._panel))
        except Exception:
            return False

    def on_save(self):
        """「保存为新建默认值」：插件当前设置 → 宿主 QSettings（按插件 ID）。"""
        if not self._owned():
            self.set_status(STALE_TEXT)
            return
        state = self.session.plugin_settings_state(self.plugin_id)
        self.session.save_derived_defaults(self.plugin_id, state)
        self.set_status(SAVED_TEXT)
        self._report("已保存", SAVED_TEXT, warning=False)

    def on_apply(self):
        """「应用到当前结果页」：先用当前设置算一遍，通过后才提交到当前页。"""
        if not self._owned():
            self.set_status(STALE_TEXT)
            return
        ok, message = self.session.apply_settings_to_current_page(self.plugin_id)
        self.set_status(message)
        self._report("已应用" if ok else "未应用", message, warning=not ok)

    def _report(self, title, text, *, warning=True):
        """提示走宿主面板的统一出口；没有宿主面板时只更新状态行。"""
        report = getattr(self._owner, "_report", None)
        if callable(report):
            report(title, text, warning=warning)

    # ------------------------------------------------------------------ 生命周期
    def panel(self):
        """当前挂载的插件面板；已释放时为 None。"""
        return self._panel

    def _release(self):
        """释放面板并通知宿主面板把自己从对话框表里摘掉；可重复调用。

        两处都按身份核对而不是只按插件 ID：旧窗口的延迟关闭事件因此摘不掉新实例的
        面板，也忘不掉新窗口。
        """
        if self._released:
            return
        self._released = True
        panel = self._panel
        self._panel = None
        if panel is not None:
            release = getattr(self.session, "release_settings_panel", None)
            if callable(release):
                try:
                    release(self.plugin_id, panel=panel)
                except TypeError:
                    # 旧替身只有按插件 ID 的签名。
                    try:
                        release(self.plugin_id)
                    except Exception:
                        pass
                except Exception:
                    pass
        unregister = getattr(self.session, "unregister_settings_dialog", None)
        if callable(unregister):
            try:
                unregister(self)
            except Exception:
                pass
        if panel is not None:
            try:
                panel.setParent(None)
                panel.deleteLater()
            except RuntimeError:
                # 宿主替换实例时已经回收过这个面板。
                pass
        forget = getattr(self._owner, "_forget_settings_dialog", None)
        if callable(forget):
            try:
                forget(self.plugin_id, self)
            except TypeError:
                try:
                    forget(self.plugin_id)
                except Exception:
                    pass
            except Exception:
                pass
        self.deleteLater()

    def closeEvent(self, event):
        self._release()
        super().closeEvent(event)

    def done(self, result):
        self._release()
        super().done(result)


__all__ = ["PluginSettingsDialog", "SAVED_TEXT"]
