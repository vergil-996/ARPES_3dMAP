"""Qt prompts used before any plug-in or user settings are loaded."""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from bandscope.core.i18n import current_language, tr
from bandscope.kernel.storage_location import Locations

_LOG = logging.getLogger(__name__)


def _message(value):
    """Format kernel diagnostics without replacing fragments inside file names."""
    from bandscope.ui.i18n import display_text

    return display_text(str(value))


def _choice(title, text, actions, *, default=None):
    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QMessageBox
    box = QMessageBox(QMessageBox.Information, tr(title), text, QMessageBox.NoButton)
    box.setTextFormat(Qt.PlainText)
    buttons = {}
    for key, label in actions:
        # Numeric choices represent actual folder paths.
        button = box.addButton(label if isinstance(key, int) else tr(label), QMessageBox.ActionRole)
        if isinstance(key, int):
            button.setProperty("i18nSkip", True)
        buttons[button] = key
    if default is not None:
        box.setDefaultButton(next(b for b, k in buttons.items() if k == default))
    box.setEscapeButton(list(buttons)[-1])
    box.exec_()
    return buttons.get(box.clickedButton(), actions[-1][0])


def _pick(title, start):
    from PyQt5.QtWidgets import QFileDialog
    name = QFileDialog.getExistingDirectory(None, tr(title), str(start),
                                            QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
    return Path(name) if name else None


def _run_progress(title, work):
    """Keep the pre-boot UI responsive during cross-volume copies."""
    import queue
    import threading
    from PyQt5 import QtCore, QtWidgets
    messages = queue.SimpleQueue()
    result = []
    error = []

    def run():
        try:
            result.append(work(messages.put))
        except Exception as exc:
            error.append(exc)

    dialog = QtWidgets.QProgressDialog(tr(title), "", 0, 0, None)
    dialog.setCancelButton(None)
    dialog.setMinimumWidth(420)
    dialog.setWindowTitle(tr("BandScope · 存储管理"))
    dialog.setWindowFlag(QtCore.Qt.WindowCloseButtonHint, False)
    loop = QtCore.QEventLoop()
    thread = threading.Thread(target=run)

    def advance():
        last = None
        while not messages.empty():
            last = messages.get()
        if last:
            dialog.setLabelText(_message(last))
        if not thread.is_alive():
            loop.quit()

    timer = QtCore.QTimer()
    timer.timeout.connect(advance)
    timer.start(80)
    dialog.show()
    thread.start()
    loop.exec_()
    timer.stop()
    thread.join()
    dialog.close()
    if error:
        raise error[0]
    return result[0]


def _recover(account, reason):
    from PyQt5.QtWidgets import QMessageBox
    while True:
        old = account.config.get("data", {}).get("path", tr("未配置"))
        choice = _choice("恢复用户数据目录",
                         tr("用户数据位置不可用\n{v1}\n\n{v3}\n\n请重新连接磁盘或定位原目录。原有数据不会被清除。",
                            v1=old, v3=_message(reason)),
                         [("retry", "重新检测"), ("locate", "重新定位"), ("new", "选择新目录"), ("exit", "退出")],
                         default="retry")
        if choice == "exit":
            return False
        if choice == "retry":
            return True
        target = _pick("定位原目录" if choice == "locate" else "选择独立的空目录", account.install)
        if not target:
            continue
        try:
            if choice == "locate":
                if "data" in account.config:
                    account.relocate(target)
                else:
                    account.select("data", target, reuse=True)
            elif any(target.iterdir()):
                if _choice("此目录已有内容", tr("{v0}\n仅可使用已识别的 BandScope 数据目录。不会合并现有文件。", v0=target),
                           [("use", "使用已有数据"), ("cancel", "取消")]) != "use":
                    continue
                account.select("data", target, reuse=True)
            else:
                if QMessageBox.question(None, tr("启用新配置"),
                                        tr("在 {v1} 使用新的空配置？\n原位置的会话与工程不会被复制或删除。"
                                           "原磁盘接回后仍可核对差异。", v1=target),
                                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                    continue
                account.select("data", target)
            return True
        except (ValueError, OSError) as exc:
            reason = str(exc)


def _first_data(account):
    roots = account.candidates()
    if not roots:
        account.select("data", account.default("data"))
        return True
    if len(roots) > 1:
        options = [(i, str(folder)) for i, folder in enumerate(roots)]
        key = _choice("选择用户数据", tr("检测到多份配置。选择本次要沿用的目录，其他目录保持原样。"),
                      options + [(None, "退出")])
        if key is None:
            return False
        account.select("data", roots[key], reuse=True)
        return True
    source = roots[0]
    target = account.default("data")
    if source == target:
        account.select("data", source, reuse=True)
        return True
    from bandscope.kernel.storage_migration import StorageMigration
    summary = _run_progress("正在核对旧版文件", lambda _: StorageMigration(account.state).inspect_source(source))
    choice = _choice("发现原有用户数据",
                     tr("原位置　{v1}\n建议位置　{v3}\n\n可迁移 {v5} 个文件，共 {v7} MiB。\n"
                        "缓存 {v9} MiB，历史或其他文件 {v11} 个，留在原位置。\n"
                        "完成迁移并验证后，再由你决定是否清理旧副本。",
                        v1=source, v3=target, v5=summary["files"], v7=f"{summary['bytes'] / 1048576:.1f}",
                        v9=f"{summary['cache_bytes'] / 1048576:.1f}", v11=summary["unknown_count"]),
                     [("move", "迁移到新位置"), ("keep", "继续使用原位置"), ("later", "稍后处理")])
    account.select("data", source, reuse=True, later=choice == "later")
    if choice == "move":
        while target:
            try:
                account.queue("data", target)
                break
            except (OSError, ValueError) as exc:
                if _choice("无法使用迁移目标", _message(exc),
                           [("choose", "另选空目录"), ("keep", "沿用原位置")]) == "keep":
                    break
                target = _pick("迁移到空目录", account.install)
    return True


def _cache(account):
    if "cache" in account.config:
        try:
            account.verify("cache")
        except (OSError, ValueError) as exc:
            from PyQt5.QtWidgets import QMessageBox
            QMessageBox.warning(None, tr("缓存位置不可用"),
                                tr("{v0}\n可继续使用不依赖缓存的功能，在存储管理中重选位置。", v0=_message(exc)))
        return True
    target = account.default("cache")
    while target:
        try:
            account.select("cache", target, reuse=(target / ".bandscope-root.json").is_file())
            return True
        except (ValueError, OSError) as exc:
            choice = _choice("选择缓存位置", tr("{v0}\n请选择当前账户独享的空目录。", v0=_message(exc)),
                             [("choose", "另选目录"), ("exit", "退出")])
            if choice == "exit":
                return False
            target = _pick("选择缓存目录", account.install)
    return False


def _confirm_previous(review):
    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QMessageBox

    groups = (("仅新位置有", "only_new"), ("仅原位置有", "only_old"), ("两处内容不同", "changed"))
    separator = "，" if current_language() == "zh" else ", "
    counts = separator.join(tr("{v0} {v2} 项", v0=tr(label), v2=len(review[key])) for label, key in groups)
    box = QMessageBox(QMessageBox.Warning, tr("核对后回到原位置"), "", QMessageBox.NoButton)
    box.setTextFormat(Qt.PlainText)
    box.setText(tr("原位置　{v1}\n新位置　{v3}\n\n{v5}。\n另有未识别项，原位置 {v7} 项，新位置 {v9} 项。",
                   v1=review["source"], v3=review["target"], v5=counts,
                   v7=review["unknown_old"], v9=review["unknown_new"]))
    box.setInformativeText(tr("回到原位置后，新位置独有的内容不会出现在当前工作区。两处文件都会保留，"
                              "不会自动合并或删除。可在存储管理的历史目录中另存需要的文件。"))
    details = [f"{tr(label)}　{path}" for label, key in groups for path in review[key]]
    if details:
        box.setDetailedText("\n".join(details))
    restore = box.addButton(tr("保留两份，回到原位置"), QMessageBox.AcceptRole)
    cancel = box.addButton(tr("取消"), QMessageBox.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec_()
    return box.clickedButton() is restore


def _resume_verification(account):
    """Run before plugin activation, while the startup lease is held."""
    if not account.begin_verification():
        return True
    from PyQt5.QtWidgets import QMessageBox
    while True:
        action = _choice("上次迁移尚未通过启动验证",
                         tr("上次使用新位置时，程序未完成正常启动验证。\n{v1}\n\n"
                            "可重试新位置，或先查看两处内容的差异。原副本尚未删除。", v1=account.check_active()),
                         [("retry", "重试新位置"), ("review", "查看差异并回到原位置"), ("exit", "退出")],
                         default="retry")
        if action != "review":
            return action == "retry"
        try:
            review = _run_progress("正在核对两处内容", lambda _: account.review_previous())
            if _confirm_previous(review):
                _run_progress("正在重新核对并切换位置", lambda _: account.restore_previous(review))
                return True
        except (ValueError, OSError) as exc:
            QMessageBox.warning(None, tr("无法切换到原位置"), tr("{v0}\n已保留两处内容。", v0=_message(exc)))


def installed_paths(executable=None):
    from PyQt5.QtWidgets import QMessageBox
    account = None
    accepted = False
    try:
        account = Locations(Path(executable or sys.executable).parent)
        with account.exclusive():
            account.enter()
            while True:
                try:
                    if "data" not in account.config and not _first_data(account):
                        return None
                    account.verify()
                    break
                except (ValueError, OSError) as exc:
                    if not _recover(account, str(exc)):
                        return None
            if not _cache(account):
                return None
            while account.config.get("pending"):
                try:
                    _run_progress("正在核对并切换存储位置", account.apply_pending)
                except Exception as exc:
                    choice = _choice("未切换存储位置",
                                     tr("{v0}\n原位置仍然有效。已复制的文件保留在目标位置。", v0=_message(exc)),
                                     [("retry", "重试"), ("cancel", "取消迁移，沿用原位置"), ("exit", "退出")])
                    if choice == "exit":
                        return None
                    if choice == "cancel":
                        account.cancel()
            if not _resume_verification(account):
                return None
            paths = account.paths()
            accepted = True
            return paths
    except Exception as exc:
        _LOG.exception("无法确定存储位置")
        QMessageBox.critical(None, tr("无法确认存储位置"),
                             tr("{v0}\n已保留原文件。请核对磁盘及其他运行实例后重试。", v0=_message(exc)))
        return None
    finally:
        if account and not accepted:
            account.close()


def confirm_migration(runtime):
    """Only invoked on a normal, healthy startup after the window has been shown."""
    from PyQt5.QtWidgets import QMessageBox
    account = runtime.storage_paths.account
    if not account or not account.config.get("verifying"):
        return True
    try:
        result = account.confirm()
        number = result["id"]
        rows = _run_progress("核对新旧副本", lambda _: runtime.storage_admin.compare(number))
        size = sum(row["size"] for row in rows if row["removable"])
        if _choice("迁移已验证",
                   tr("当前目录　{v1}\n原目录　{v3}\n\n已核实的旧副本占用约 {v5} MiB。\n"
                      "已变化、未迁移或在用的文件会保留。",
                      v1=result["target"], v3=result["source"], v5=f"{size / 1048576:.1f}"),
                   [("delete", "删除已验证的旧副本"), ("keep", "保留备份，稍后处理")], default="keep") == "delete":
            receipt = _run_progress("正在核对并移除旧副本", lambda _: runtime.storage_admin.remove_verified(number))
            QMessageBox.information(None, tr("处理结果"),
                                    tr("移除 {v1} 项，跳过 {v3} 项。可在历史目录中查看。",
                                       v1=receipt["count"], v3=len(receipt["skipped"])))
        return True
    except Exception as exc:
        _LOG.exception("迁移收尾失败")
        QMessageBox.warning(None, tr("旧副本已保留"), tr("{v0}\n请在存储管理中核对原位置。", v0=_message(exc)))
        return not account.config.get("verifying")
