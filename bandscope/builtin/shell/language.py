"""One application-wide language choice presented by the toolbar and settings."""
from __future__ import annotations

from PyQt5 import QtCore as C, QtGui as G, QtWidgets as W

from bandscope.core import i18n
from bandscope.ui import theme


def _system_label():
    return i18n.tr("跟随系统")


def _globe():
    image = G.QPixmap(40, 40)
    image.fill(C.Qt.transparent)
    image.setDevicePixelRatio(2)
    painter = G.QPainter(image)
    painter.setRenderHint(G.QPainter.Antialiasing)
    painter.setPen(G.QPen(G.QColor(theme.TEXT_1), 1.35))
    painter.drawEllipse(C.QRectF(1.6, 1.6, 16.8, 16.8))
    painter.drawEllipse(C.QRectF(6.1, 1.6, 7.8, 16.8))
    painter.drawLine(2, 10, 18, 10)
    painter.end()
    return G.QIcon(image)


class LanguageButton(W.QToolButton):
    def __init__(self, parent, choose):
        super().__init__(parent)
        self.setObjectName("ShellLanguageButton")
        self.setProperty("i18nSkip", True)
        self.setProperty("buttonKind", "quiet")
        self.setFixedSize(64, 26)
        self.setFocusPolicy(C.Qt.StrongFocus)
        self.setToolButtonStyle(C.Qt.ToolButtonTextBesideIcon)
        self.setIconSize(C.QSize(18, 18))
        self.setPopupMode(W.QToolButton.InstantPopup)
        self.setCursor(C.Qt.PointingHandCursor)
        menu = W.QMenu(self)
        self.setMenu(menu)
        self.group = W.QActionGroup(self)
        for code, name in {i18n.SYSTEM: "", **i18n.LANGUAGES}.items():
            action = menu.addAction(name)
            action.setData(code)
            action.setProperty("i18nSkip", True)
            action.setCheckable(True)
            self.group.addAction(action)
        self.group.triggered.connect(lambda action: choose(action.data()))
        menu.aboutToShow.connect(self.retranslate_ui)
        self.apply_theme()
        self.retranslate_ui()

    def apply_theme(self):
        self.setIcon(_globe())
        self.setStyleSheet(theme.tool_button_qss("quiet", raised=True)
                           + "QToolButton::menu-indicator {width:0px;height:0px;}")

    def retranslate_ui(self):
        self.setText(i18n.current_language().upper())
        caption = i18n.tr("界面语言")
        self.setAccessibleName(caption)
        self.setToolTip(caption + " · Language")
        for action in self.group.actions():
            code = action.data()
            if code == i18n.SYSTEM:
                action.setText(_system_label())
            action.setChecked(code == i18n.language_preference())


class LanguagePage(W.QWidget):
    def __init__(self, parent, choose, choose_publication):
        super().__init__(parent)
        self.setObjectName("ShellLanguagePage")
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        layout.setSpacing(16)
        heading = W.QLabel("语言", self)
        font = heading.font()
        font.setPointSize(14)
        font.setBold(True)
        heading.setFont(font)
        layout.addWidget(heading)
        form = W.QFormLayout()
        form.setVerticalSpacing(14)
        self.interface = W.QComboBox(self)
        self.publication = W.QComboBox(self)
        self.interface.setObjectName("interface_language")
        self.publication.setObjectName("publication_language")
        self.interface.addItem(_system_label(), i18n.SYSTEM)
        for combo in (self.interface, self.publication):
            combo.setProperty("i18nSkip", True)
            combo.setMinimumWidth(190)
            for code, name in i18n.LANGUAGES.items():
                combo.addItem(name, code)
        form.addRow("界面语言", self.interface)
        form.addRow("出版图默认语言", self.publication)
        layout.addLayout(form)
        note = W.QLabel("界面语言立即生效。工作区图表使用英语，出版图可单独选择语言。", self)
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch()
        self.retranslate_ui()
        self.interface.currentIndexChanged.connect(lambda _: choose(self.interface.currentData()))
        self.publication.currentIndexChanged.connect(lambda _: choose_publication(self.publication.currentData()))

    def retranslate_ui(self):
        with C.QSignalBlocker(self.interface), C.QSignalBlocker(self.publication):
            self.interface.setItemText(0, _system_label())
            self.interface.setCurrentIndex(self.interface.findData(i18n.language_preference()))
            self.publication.setCurrentIndex(self.publication.findData(i18n.publication_language()))
