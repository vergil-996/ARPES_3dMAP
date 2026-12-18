# -*- coding: utf-8 -*-
"""builtin.updates 的 Qt 编排层：启动自动检查、更新提示、下载校验与安装启动。

状态归属与边界：
- 网络与文件操作全部经 `UpdateService`（`core.updates` 实现）完成；本模块只负责
  线程、对话框、进度与设置页忙碌联动，不跨插件读取主窗口或外壳私有字段。
- 模块导入期不创建控件/线程/定时器；`UpdateController` 仅在存在
  `QCoreApplication` 且非 `--smoke` 启动时由插件入口创建并启动。
- `--smoke` / 无 QApplication：不调度自动检查；断网自动检查失败静默记录，不弹窗、
  不抛异常，首启不因此失败。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from PyQt5.QtCore import QCoreApplication, QObject, Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QMessageBox,
    QProgressDialog,
)

from bandscope.app_metadata import (
    APP_NAME,
    GITHUB_RELEASES_URL,
    TRUSTED_SIGNER_CERT_SHA256,
    is_frozen_build,
)
from bandscope.builtin.updates.settings_page import MatelabLoginDialog
from bandscope.builtin.updates.sources import SOURCE_MATELAB
from bandscope.builtin.updates.update_service import UpdateError

#: 启动后延迟 5 秒再检查（与旧实现一致），之后每小时轮询一次到期判定。
AUTO_CHECK_INITIAL_DELAY_MS = 5000
AUTO_CHECK_POLL_INTERVAL_MS = 60 * 60 * 1000


def is_smoke_invocation(argv: Optional[List[str]] = None) -> bool:
    """判断当前是否冒烟启动：命令行 `--smoke` 或显式 `BANDSCOPE_SMOKE`。"""
    args = list(sys.argv[1:] if argv is None else argv)
    if "--smoke" in args:
        return True
    return os.environ.get("BANDSCOPE_SMOKE", "").strip().lower() in ("1", "true", "yes", "on")


class _ReleaseCheckThread(QThread):
    """后台检查更新并评估插件升级影响：网络与解析都不在界面线程做。"""

    completed = pyqtSignal(object)

    def __init__(self, service: Any, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._service = service

    def run(self) -> None:  # noqa: D401 - QThread 入口
        try:
            payload = dict(self._service.check_for_update() or {})
        except Exception as exc:  # noqa: BLE001 - 线程内兜底转成失败回执
            payload = {
                "ok": False,
                "code": "update_check_failed",
                "message": str(exc),
                "update_available": False,
                "latest_version": "",
                "current_version": getattr(self._service, "app_version", ""),
            }
        if (
            payload.get("ok")
            and payload.get("update_available")
            and not self.isInterruptionRequested()
        ):
            target = str(
                payload.get("latest_version")
                or (payload.get("release") or {}).get("version", "")
            )
            try:
                payload["plugin_impact"] = dict(
                    self._service.evaluate_plugin_impact(target) or {}
                )
            except Exception as exc:  # noqa: BLE001 - 影响评估失败不阻断更新提示
                payload["plugin_impact"] = {
                    "ok": False,
                    "message": str(exc),
                    "report": None,
                    "text": "",
                    "catalog_available": False,
                    "catalog_error": str(exc),
                    "has_blocking": False,
                }
        self.completed.emit(payload)


class _InstallerDownloadThread(QThread):
    """后台下载安装包并在同一工作线程完成 SHA-256 与签名校验。"""

    progress_changed = pyqtSignal(object, object)
    completed = pyqtSignal(object, object)
    failed = pyqtSignal(str)

    def __init__(self, service: Any, installer: Any, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._service = service
        self._installer = installer

    def _report_progress(self, received: int, total: int) -> None:
        if self.isInterruptionRequested():
            raise UpdateError("下载已取消。")
        self.progress_changed.emit(int(received or 0), int(total or 0))

    def run(self) -> None:  # noqa: D401 - QThread 入口
        try:
            result = self._service.download_installer(
                self._installer,
                progress=self._report_progress,
            )
            if not isinstance(result, Mapping) or not result.get("ok"):
                message = (
                    str(result.get("message") or "下载安装包失败。")
                    if isinstance(result, Mapping)
                    else "下载安装包失败。"
                )
                self.failed.emit(message)
                return
            path = str(result.get("path") or "")
            digest = str(result.get("sha256") or "")
            if self.isInterruptionRequested():
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError:
                    pass
                self.failed.emit("下载已取消。")
                return
            verification = self._service.verify_installer(path, digest)
            if not isinstance(verification, Mapping) or not verification.get("ok"):
                message = (
                    str(verification.get("message") or "安装包校验失败。")
                    if isinstance(verification, Mapping)
                    else "安装包校验失败。"
                )
                self.failed.emit(message)
                return
            self.completed.emit(path, dict(verification))
        except Exception as exc:  # noqa: BLE001 - 下载/校验异常都转成明确失败回执
            self.failed.emit(str(exc))


class UpdateController(QObject):
    """应用更新编排：自动检查、更新提示、下载/校验/启动与设置页忙碌联动。"""

    busy_changed = pyqtSignal(bool)
    #: (level, message)；level 为空表示只更新状态文字，不弹 Toast。
    status_changed = pyqtSignal(str, str)
    check_completed = pyqtSignal(object)
    credentials_changed = pyqtSignal()

    def __init__(
        self,
        service: Any,
        parent: Optional[QObject] = None,
        *,
        frozen: Optional[bool] = None,
        app_version: Optional[str] = None,
        flavor: Optional[str] = None,
        initial_delay_ms: int = AUTO_CHECK_INITIAL_DELAY_MS,
        poll_interval_ms: int = AUTO_CHECK_POLL_INTERVAL_MS,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._frozen = bool(is_frozen_build() if frozen is None else frozen)
        self._app_version = str(app_version or getattr(service, "app_version", ""))
        self._flavor = str(flavor or getattr(service, "flavor", ""))
        self._initial_delay_ms = max(0, int(initial_delay_ms))
        self._poll_interval_ms = max(0, int(poll_interval_ms))
        self._check_thread: Optional[_ReleaseCheckThread] = None
        self._download_thread: Optional[_InstallerDownloadThread] = None
        self._progress_dialog: Optional[QProgressDialog] = None
        self._manual_check = False
        self._active_release: Optional[Dict[str, Any]] = None
        self._prompt_active = False
        self._pages: List[Any] = []
        self._auto_timer: Optional[QTimer] = None
        self._started = False
        self._closing = False
        self._busy_state = False
        self.last_check_payload: Optional[Dict[str, Any]] = None

    # -- 状态查询 ---------------------------------------------------------

    @property
    def frozen(self) -> bool:
        return self._frozen

    @property
    def service(self) -> Any:
        return self._service

    def is_started(self) -> bool:
        return self._started

    def is_busy(self) -> bool:
        return self._busy_state

    def on_source_changed(self, source: str = "") -> None:
        """更新源切换后清理旧源的活动 release / 检查结果，避免旧源状态串用（G6-045）。"""
        self._active_release = None
        self.last_check_payload = None
        self._manual_check = False

    def _compute_busy(self) -> bool:
        return bool(
            self._check_thread is not None
            or self._download_thread is not None
            or self._prompt_active
        )

    def _sync_busy(self) -> None:
        busy = self._compute_busy()
        if busy == self._busy_state:
            return
        self._busy_state = busy
        try:
            self.busy_changed.emit(busy)
        except RuntimeError:
            pass

    # -- 设置页联动 -------------------------------------------------------

    def attach_page(self, page: Any) -> None:
        if page is None:
            return
        if any(existing is page for existing in self._pages):
            return
        self._pages.append(page)
        try:
            page.destroyed.connect(self._on_page_destroyed)
        except Exception:
            pass
        try:
            page._set_busy(self.is_busy())
        except Exception:
            pass

    def _on_page_destroyed(self, obj: Any = None) -> None:
        if obj is None:
            self._pages = []
            return
        self._pages = [page for page in self._pages if page is not obj]

    def _prune_pages(self, *_args: Any) -> None:
        # 保留仍由设置窗口持有的页面；Qt destroyed 信号会移除已销毁页面。
        self._pages = [page for page in self._pages if page is not None]

    def _attached_pages(self) -> List[Any]:
        self._prune_pages()
        return list(self._pages)

    def _has_attached_page(self) -> bool:
        return bool(self._attached_pages())

    def _page_busy(self) -> bool:
        for page in self._attached_pages():
            try:
                if page.is_busy():
                    return True
            except Exception:
                continue
        return False

    def _page_active(self) -> bool:
        """设置页处于活动（可见/已激活）状态时暂停自动检查（G6-044）。"""
        for page in self._attached_pages():
            try:
                getter = getattr(page, "is_active", None)
                if callable(getter):
                    if bool(getter()):
                        return True
                    continue
                visible = getattr(page, "isVisible", None)
                if callable(visible) and bool(visible()):
                    return True
            except Exception:
                continue
        return False

    def _dialog_parent(self) -> Any:
        app = QApplication.instance()
        if app is not None:
            active = app.activeWindow()
            if active is not None:
                return active
        for page in self._attached_pages():
            try:
                window = page.window()
            except Exception:
                window = None
            if window is not None:
                return window
        return None

    def _emit_status(self, level: str, text: str) -> None:
        try:
            self.status_changed.emit(str(level or ""), str(text or ""))
        except RuntimeError:
            pass

    # -- 启动自动检查 -----------------------------------------------------

    def start(
        self,
        *,
        initial_delay_ms: Optional[int] = None,
        poll_interval_ms: Optional[int] = None,
    ) -> bool:
        """按延迟 + 周期调度自动检查；无 QCoreApplication 或 --smoke 时不启动。"""
        if self._closing:
            return False
        if QCoreApplication.instance() is None:
            return False
        if is_smoke_invocation():
            return False
        if self._started:
            return True
        delay = self._initial_delay_ms if initial_delay_ms is None else max(0, int(initial_delay_ms))
        poll = self._poll_interval_ms if poll_interval_ms is None else max(0, int(poll_interval_ms))
        self._started = True
        if delay > 0:
            QTimer.singleShot(delay, self.check_automatically)
        else:
            QTimer.singleShot(0, self.check_automatically)
        if poll > 0:
            timer = QTimer(self)
            timer.setInterval(poll)
            timer.timeout.connect(self.check_automatically)
            timer.start()
            self._auto_timer = timer
        return True

    # 语义别名：由插件入口或测试显式启动调度。
    start_automatic_checks = start

    def check_automatically(self) -> bool:
        """到期且没有进行中的检查/下载/设置页检查时启动后台检查。"""
        if self._closing:
            return False
        if QCoreApplication.instance() is None:
            return False
        if self._page_active():
            return False
        if self._page_busy():
            return False
        if self._check_thread is not None or self._download_thread is not None:
            return False
        if self._prompt_active:
            return False
        try:
            due = bool(self._service.automatic_check_due())
        except Exception:
            return False
        if not due:
            return False
        return self.check_for_updates(manual=False)

    # -- 检查更新 ---------------------------------------------------------

    def check_for_updates(self, manual: bool = True) -> bool:
        if self._closing:
            return False
        if not manual and self._page_active():
            # 设置页活动时只暂停自动检查；手动检查不受影响。
            return False
        if self._check_thread is not None:
            if manual:
                self._show_message("检查更新", "正在检查更新，请稍候。")
                self._emit_status("warning", "正在检查更新，请稍候。")
            return False
        if self._download_thread is not None:
            if manual:
                self._show_message("更新进行中", "新版安装包正在下载。")
                self._emit_status("warning", "新版安装包正在下载。")
            return False
        if self._page_busy():
            if manual:
                self._show_message("检查更新", "正在检查更新，请稍候。")
                self._emit_status("warning", "正在检查更新，请稍候。")
            return False
        if self._prompt_active:
            return False
        try:
            source = self._service.current_source()
        except Exception:
            source = ""
        if source == SOURCE_MATELAB:
            has_credentials = self._service.stored_matelab_credentials() is not None
            if not has_credentials:
                if not manual:
                    return False
                credentials = self._prompt_matelab_login()
                if credentials is None:
                    self._emit_status("warning", "未设置 MatElab 账号，已取消检查更新。")
                    return False
                try:
                    self._service.save_settings(SOURCE_MATELAB, credentials)
                except Exception as exc:  # noqa: BLE001
                    self._emit_status("warning", f"保存 MatElab 账号失败：{exc}")
                    return False
                try:
                    self.credentials_changed.emit()
                except RuntimeError:
                    pass
        self._manual_check = bool(manual)
        thread = _ReleaseCheckThread(self._service, self)
        thread.completed.connect(self._on_check_completed)
        thread.finished.connect(self._on_check_thread_finished)
        self._check_thread = thread
        self._sync_busy()
        self._emit_status("", "正在检查更新……")
        thread.start()
        return True

    def _prompt_matelab_login(self) -> Any:
        dialog = MatelabLoginDialog(
            self._dialog_parent(),
            username=self._service.stored_matelab_username(),
        )
        try:
            if dialog.exec_() != QDialog.Accepted:
                return None
            return dialog.credentials()
        finally:
            dialog.deleteLater()

    def _on_check_completed(self, payload: Any) -> None:
        data = dict(payload or {})
        self.last_check_payload = data
        try:
            self.check_completed.emit(data)
        except RuntimeError:
            pass
        manual = bool(self._manual_check)
        if not data.get("ok"):
            self._on_check_failed(str(data.get("message") or "检查更新失败。"))
            return
        if not data.get("update_available"):
            if manual and not self._has_attached_page():
                current = str(data.get("current_version") or self._app_version)
                latest = str(data.get("latest_version") or "")
                source_label = str(data.get("source_label") or "")
                self._show_message(
                    "已经是最新版本",
                    f"当前版本：v{current}\n{source_label or '更新源'} 最新正式版：v{latest}",
                )
            return
        version = str(data.get("latest_version") or (data.get("release") or {}).get("version") or "")
        should_prompt = True
        try:
            should_prompt = bool(
                self._service.should_prompt_for_version(version, manual=manual)
            )
        except Exception:
            should_prompt = manual
        if not should_prompt:
            return
        self._active_release = data
        self._prompt_for_update(data)

    def _source_failure_hint(self) -> str:
        """按当前更新源给出失败后的操作提示（含代理 / VPN 与 MatElab 账号说明）。"""
        try:
            source = self._service.current_source()
        except Exception:
            source = ""
        if source == SOURCE_MATELAB:
            return (
                "请确认 MatElab 账号可以正常登录，且当前网络能够访问所内服务器 "
                "eln.iphy.ac.cn；如需修改账号或切换更新源，请在「更新设置」中修改。"
            )
        return (
            "如果当前网络无法直接访问 GitHub，请先开启 VPN 或网络代理，"
            "再打开「更新设置」点击「检查更新」。"
        )

    def _on_check_failed(self, message: str) -> None:
        message = str(message or "")
        if self._manual_check:
            self._show_message("检查更新失败", message, QMessageBox.Warning)
            self._emit_status("warning", f"检查更新失败：{message}")
            return
        try:
            snoozed = bool(self._service.failure_snoozed())
        except Exception:
            snoozed = False
        if snoozed:
            # 三天失败免打扰期内保持静默，但 12 小时周期的检查仍照常发起。
            logger = getattr(self._service, "logger", None)
            if logger is not None:
                try:
                    logger.info("自动检查更新失败（免打扰期内静默）：%s", message)
                except Exception:
                    pass
            return
        clicked_snooze = self._show_message(
            "自动检查更新失败",
            f"{message}\n\n{self._source_failure_hint()}",
            QMessageBox.Warning,
            extra_button="三天内不再提示",
        )
        if clicked_snooze:
            try:
                self._service.snooze_failure()
            except Exception:
                pass
            self._emit_status("info", "已设置三天内不再提示自动检查失败。")
        else:
            self._emit_status("warning", f"自动检查更新失败：{message}")

    def _on_check_thread_finished(self) -> None:
        thread = self.sender()
        if thread is not self._check_thread:
            if thread is not None:
                thread.deleteLater()
            return
        self._check_thread = None
        self._sync_busy()
        if thread is not None:
            thread.deleteLater()

    # -- 更新提示 ---------------------------------------------------------

    @staticmethod
    def _impact_mapping(payload: Mapping[str, Any]) -> Dict[str, Any]:
        impact = payload.get("plugin_impact") if isinstance(payload, Mapping) else None
        if isinstance(impact, Mapping):
            return dict(impact)
        return {}

    def _impact_text(self, payload: Mapping[str, Any]) -> str:
        impact = self._impact_mapping(payload)
        return str(impact.get("text") or "")

    def _make_update_prompt_box(self, payload: Dict[str, Any]):
        release = dict(payload.get("release") or {})
        latest = str(payload.get("latest_version") or release.get("version") or "")
        current = str(payload.get("current_version") or self._app_version)
        flavor = str(payload.get("flavor") or self._flavor)
        box = QMessageBox(self._dialog_parent())
        box.setWindowTitle(f"{APP_NAME} 更新")
        box.setIcon(QMessageBox.Information)
        box.setText(
            f"发现 BandScope v{latest}\n"
            f"当前版本为 v{current}，构建类型为 {flavor}。"
        )
        notes = (str(release.get("notes") or "") or "本次 Release 未填写更新说明。").strip()
        if len(notes) > 1600:
            notes = notes[:1600].rstrip() + "\n……"
        details = ["更新说明：\n" + notes]
        impact_text = self._impact_text(payload)
        if impact_text:
            details.append("插件影响：\n" + impact_text)
        box.setDetailedText("\n\n".join(details))
        if self._frozen:
            primary = box.addButton("下载并安装", QMessageBox.AcceptRole)
        else:
            primary = box.addButton("打开 Release 页面", QMessageBox.AcceptRole)
        later = box.addButton("稍后", QMessageBox.RejectRole)
        skip = box.addButton("跳过此版本", QMessageBox.DestructiveRole)
        snooze = box.addButton("一周内不再提示", QMessageBox.ActionRole)
        impact = self._impact_mapping(payload)
        report = impact.get("report")
        blocking = bool(
            impact.get("has_blocking")
            or getattr(report, "has_blocking", False)
        )
        box.setDefaultButton(later if blocking else primary)
        box.setEscapeButton(later)
        buttons = {
            "primary": primary,
            "later": later,
            "skip": skip,
            "snooze": snooze,
        }
        return box, buttons

    def _prompt_for_update(self, payload: Dict[str, Any]) -> None:
        if self._closing or QApplication.instance() is None:
            return
        box, buttons = self._make_update_prompt_box(payload)
        previous = self._prompt_active
        self._prompt_active = True
        self._sync_busy()
        try:
            box.exec_()
            clicked = box.clickedButton()
        finally:
            self._prompt_active = previous
            self._sync_busy()
        self._handle_update_choice(clicked, buttons, payload)

    def _handle_update_choice(
        self,
        clicked: Any,
        buttons: Mapping[str, Any],
        payload: Dict[str, Any],
    ) -> None:
        release = dict(payload.get("release") or {})
        version = str(payload.get("latest_version") or release.get("version") or "")
        if clicked is buttons.get("snooze"):
            self._service.snooze_new_version()
            self._emit_status("info", "已设置一周内不再提示新版本。")
            return
        if clicked is buttons.get("skip"):
            self._service.skip_version(version)
            self._emit_status("info", f"已跳过版本 v{version}。")
            return
        if clicked is not buttons.get("primary"):
            return
        self._service.clear_skipped_version()
        if not self._frozen:
            url = str(release.get("page_url") or GITHUB_RELEASES_URL)
            QDesktopServices.openUrl(QUrl(url))
            return
        self._start_download(payload)

    # -- 下载 / 校验 / 启动 -----------------------------------------------

    def _start_download(self, payload: Dict[str, Any]) -> None:
        if self._closing:
            return
        installer = payload.get("installer")
        if not isinstance(installer, Mapping) or not installer:
            self._show_message(
                "无法自动更新",
                f"Release 中没有适用于 {self._flavor} 的安装包。",
                QMessageBox.Warning,
            )
            self._emit_status("warning", f"Release 中没有适用于 {self._flavor} 的安装包。")
            return
        if self._download_thread is not None:
            return
        self._active_release = dict(payload)
        parent = self._dialog_parent()
        dialog = QProgressDialog("正在下载新版安装包……", "取消", 0, 1000, parent)
        dialog.setWindowTitle(f"更新 {APP_NAME}")
        dialog.setWindowModality(Qt.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setValue(0)
        thread = _InstallerDownloadThread(self._service, dict(installer), self)
        thread.progress_changed.connect(self._on_download_progress)
        thread.completed.connect(self._on_download_completed)
        thread.failed.connect(self._on_download_failed)
        thread.finished.connect(self._on_download_thread_finished)
        dialog.canceled.connect(thread.requestInterruption)
        self._progress_dialog = dialog
        self._download_thread = thread
        self._sync_busy()
        self._emit_status("", "正在下载新版安装包……")
        dialog.show()
        thread.start()

    def _on_download_progress(self, received: Any, total: Any) -> None:
        dialog = self._progress_dialog
        if dialog is None:
            return
        try:
            received = max(0, int(received))
            total = max(0, int(total))
        except (TypeError, ValueError):
            return
        if total:
            permille = min(1000, int(received * 1000 / total))
            dialog.setRange(0, 1000)
            dialog.setValue(permille)
            dialog.setLabelText(
                f"正在下载新版安装包…… {received / (1024 ** 2):.1f} / {total / (1024 ** 2):.1f} MiB"
            )
        else:
            dialog.setRange(0, 0)
            dialog.setLabelText(f"正在下载新版安装包…… {received / (1024 ** 2):.1f} MiB")

    def _on_download_failed(self, message: str) -> None:
        if message == "下载已取消。":
            self._emit_status("", "已取消下载。")
            return
        self._show_message("更新下载失败", message, QMessageBox.Critical)
        self._emit_status("warning", f"更新下载失败：{message}")

    def _on_download_completed(self, path: Any, verification: Any) -> None:
        dialog = self._progress_dialog
        if dialog is not None:
            dialog.setRange(0, 1000)
            dialog.setValue(1000)
        if isinstance(verification, Mapping):
            if not verification.get("ok", True):
                self._show_message(
                    "安装包校验失败",
                    str(verification.get("message") or "无法确认安装包完整性。"),
                    QMessageBox.Critical,
                )
                return
            verify_map = dict(verification)
        elif verification is not None and hasattr(verification, "signature_valid"):
            verify_map = {
                "ok": True,
                "sha256": str(getattr(verification, "sha256", "") or ""),
                "signature_status": str(getattr(verification, "signature_status", "") or ""),
                "signature_valid": bool(getattr(verification, "signature_valid", False)),
            }
        else:
            self._show_message("安装包校验失败", "无法确认安装包完整性。", QMessageBox.Critical)
            return

        if verify_map.get("signature_valid"):
            signature_text = "Windows 数字签名有效。"
            icon = QMessageBox.Information
        elif TRUSTED_SIGNER_CERT_SHA256:
            signature_text = "Windows 数字签名校验失败。"
            icon = QMessageBox.Critical
        else:
            signature_text = (
                f"尚未配置发布证书校验（签名状态：{verify_map.get('signature_status') or '未知'}）。\n"
                "首次正式发布前建议配置代码签名证书。"
            )
            icon = QMessageBox.Warning

        target_version = str(
            (self._active_release or {}).get("latest_version")
            or ((self._active_release or {}).get("release") or {}).get("version")
            or self._app_version
        )
        try:
            impact = dict(
                self._service.evaluate_plugin_impact(
                    target_version, refresh_catalog=False
                )
                or {}
            )
        except Exception as exc:  # noqa: BLE001
            impact = {
                "ok": False,
                "message": str(exc),
                "report": None,
                "text": "",
                "has_blocking": False,
            }
        previous = self._prompt_active
        self._prompt_active = True
        self._sync_busy()
        try:
            confirmed = self._confirm_install(path, verify_map, impact)
        finally:
            self._prompt_active = previous
            self._sync_busy()
        if not confirmed:
            self._emit_status("", "已取消安装。")
            return
        receipt = self._service.launch_installer(path)
        if not isinstance(receipt, Mapping) or not receipt.get("ok"):
            message = (
                str(receipt.get("message") or "无法启动安装程序。")
                if isinstance(receipt, Mapping)
                else "无法启动安装程序。"
            )
            self._show_message("无法启动安装程序", message, QMessageBox.Critical)
            self._emit_status("warning", f"无法启动安装程序：{message}")
            return
        self._quit_application()

    def _quit_application(self) -> None:
        if QApplication.instance() is not None:
            QApplication.quit()

    def _confirm_install(
        self,
        path: Any,
        verification: Mapping[str, Any],
        impact: Mapping[str, Any],
    ) -> bool:
        if self._closing or QApplication.instance() is None:
            return False
        box = QMessageBox(self._dialog_parent())
        box.setWindowTitle("安装 BandScope 更新")
        signature_valid = bool(verification.get("signature_valid"))
        signature_status = str(verification.get("signature_status") or "")
        if signature_valid:
            signature_text = "Windows 数字签名有效。"
            icon = QMessageBox.Information
        elif TRUSTED_SIGNER_CERT_SHA256:
            signature_text = "Windows 数字签名校验失败。"
            icon = QMessageBox.Critical
        else:
            signature_text = (
                f"尚未配置发布证书校验（签名状态：{signature_status or '未知'}）。\n"
                "首次正式发布前建议配置代码签名证书。"
            )
            icon = QMessageBox.Warning
        box.setIcon(icon)
        try:
            source = self._service.current_source()
        except Exception:
            source = ""
        source_label = "MatElab" if source == SOURCE_MATELAB else "GitHub"
        box.setText(f"安装包下载完成，{source_label} 记录的 SHA-256 校验已通过。")
        box.setInformativeText(
            f"{signature_text}\n\n启动安装程序后 BandScope 将退出；安装器会在原目录覆盖升级，不会删除用户设置。"
        )
        impact_text = str(impact.get("text") or "") if isinstance(impact, Mapping) else ""
        if impact_text:
            box.setDetailedText("插件影响（已重新评估）：\n" + impact_text)
        install_button = box.addButton("启动安装程序", QMessageBox.AcceptRole)
        cancel_button = box.addButton("取消", QMessageBox.RejectRole)
        report = impact.get("report") if isinstance(impact, Mapping) else None
        blocking = bool(
            (impact.get("has_blocking") if isinstance(impact, Mapping) else False)
            or getattr(report, "has_blocking", False)
        )
        box.setDefaultButton(
            install_button if signature_valid and not blocking else cancel_button
        )
        box.setEscapeButton(cancel_button)
        box.exec_()
        return box.clickedButton() is install_button

    def _on_download_thread_finished(self) -> None:
        thread = self.sender()
        if thread is not self._download_thread:
            if thread is not None:
                thread.deleteLater()
            return
        self._download_thread = None
        self._sync_busy()
        if thread is not None:
            thread.deleteLater()
        dialog = self._progress_dialog
        self._progress_dialog = None
        if dialog is not None:
            dialog.close()
            dialog.deleteLater()

    # -- 消息与关闭 -------------------------------------------------------

    def _show_message(
        self,
        title: str,
        text: str,
        icon: int = QMessageBox.Information,
        extra_button: Optional[str] = None,
    ) -> bool:
        if self._closing or QApplication.instance() is None or QApplication.closingDown():
            return False
        box = QMessageBox(self._dialog_parent())
        box.setWindowTitle(title)
        box.setIcon(icon)
        box.setText(str(text))
        box.setStandardButtons(QMessageBox.Ok)
        extra = box.addButton(extra_button, QMessageBox.ActionRole) if extra_button else None
        if extra is not None:
            box.setDefaultButton(box.button(QMessageBox.Ok))
            box.setEscapeButton(box.button(QMessageBox.Ok))
        box.exec_()
        return extra is not None and box.clickedButton() is extra

    def shutdown(self, wait_ms: int = 2000) -> None:
        self._closing = True
        timer = self._auto_timer
        self._auto_timer = None
        if timer is not None:
            try:
                timer.stop()
                timer.deleteLater()
            except RuntimeError:
                pass
        for thread in (self._check_thread, self._download_thread):
            if thread is not None and thread.isRunning():
                thread.requestInterruption()
                if not thread.wait(wait_ms):
                    try:
                        thread.terminate()
                        thread.wait(1000)
                    except RuntimeError:
                        pass
        self._check_thread = None
        self._download_thread = None
        dialog = self._progress_dialog
        self._progress_dialog = None
        if dialog is not None:
            try:
                dialog.close()
                dialog.deleteLater()
            except RuntimeError:
                pass
        self._prompt_active = False
        self._sync_busy()
        try:
            detach = getattr(self._service, "detach_controller", None)
            if callable(detach):
                detach(self)
        except Exception:
            pass
