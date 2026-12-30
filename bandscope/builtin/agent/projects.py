# -*- coding: utf-8 -*-
"""插件制作 2.0 工程宿主：静态检查、离屏交互自测、受授权保护的热加载与回滚。

- 工程存储复用内核 `bandscope.kernel.projects.ProjectStore`（50 份修订快照、基线冲突检测）；
- 静态检查复用 `bandscope.kernel.projects.check_project_directory`（不导入插件源码）；
- 离屏自测复用 `bandscope.kernel.selftest_runner.run_selftest`（离屏子进程 + Job Object + 合成数据）；
- 热加载/回滚委托给一个 `TrialHost`（真实运行时里包装 `kernel.trial.TrialManager`）；
- `load_project` / `reload_project` 必须经统一三档授权裁决，`INSTALL` 与
  `REPLACE_CORE_PROVIDER` 永不自动批准，本模块没有安装导出工具。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Dict, Mapping, NamedTuple, Optional, Sequence

from bandscope.contracts.agent import (
    ACTION_ACCESS_MIN_APP, ACTION_ACCESS_VERSION, ACTION_SCOPES, AuthorizationClass, SelfTestReport,
)
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.plugin import PluginOrigin
from bandscope.kernel import compat as compat_module
from bandscope.kernel import manifest as manifest_module
from bandscope.kernel import projects as projects_module
from bandscope.kernel import selftest_runner as selftest_runner_module
from bandscope.kernel.policy import SelftestEvidence

from .auth import AuthorizationManager
from .jobs import cancel_requested
from .project_search import (
    DEFAULT_REGEX_BUDGET_S,
    MAX_CONTEXT_LINE_CHARS,
    MAX_READ_RANGE_LINES,
    MAX_RECEIPT_BYTES,
    RegexCancelled,
    RegexCompileError,
    RegexTimeout,
    apply_literal_edits,
    compact_json_bytes,
    compile_line_matcher,
    crop_line,
    split_lines_keepends,
    strip_line_ending,
)


def _error(code: str, message: str, **details: Any) -> Dict[str, Any]:
    payload = {"ok": False, "error_code": code, "message": message}
    payload.update(details)
    return payload


def _action_ids(payload: Mapping[str, Any]) -> Dict[str, str]:
    """同名但换了贡献类型也应重新选择。"""
    items = {}
    classic = payload.get("contributes")
    if isinstance(classic, dict):
        for kind in ("agent_tools", "canvas_tools"):
            ids = classic.get(kind)
            if isinstance(ids, list):
                items.update((key, kind) for key in ids if isinstance(key, str))
    extensions = payload.get("extensions")
    rows = extensions.get("contributes") if isinstance(extensions, dict) else None
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                items[row["id"]] = str(row.get("point") or "")
    return items


def _manifest_payload(raw: bytes | str) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise projects_module.ProjectError("manifest_invalid", f"plugin.json 不是有效 JSON：{exc}") from exc
    if not isinstance(value, dict):
        raise projects_module.ProjectError("manifest_invalid", "plugin.json 顶层必须是对象。")
    return value


def _apply_access(payload: dict, scopes: Mapping[str, str]) -> None:
    payload["action_access"] = {"version": ACTION_ACCESS_VERSION, "actions": dict(scopes)}
    requirement = payload.get("requires_app")
    if not compat_module.requires_app_at_least(requirement, ACTION_ACCESS_MIN_APP):
        parsed = compat_module.parse_requires_app(requirement)
        if parsed.valid and not parsed.exact:
            floor = f">={ACTION_ACCESS_MIN_APP}"
            if requirement in (">=2.0.0,<3.0.0", ">=2.0.6,<3.0.0"):
                payload["requires_app"] = f"{floor},<3.0.0"
            else:
                payload["requires_app"] = f"{floor},{requirement}"


def _authoring_manifest(pid: str, content: str, previous: Optional[bytes] = None) -> str:
    """模型可以改业务，不可借整写、局部替换或重放旧清单更改作者选择。"""
    payload = _manifest_payload(content)
    if payload.get("id") != pid:
        raise projects_module.ProjectError("manifest_invalid", f"plugin.json 的 id 必须等于 {pid!r}。")
    old = _manifest_payload(previous) if previous is not None else {}
    old_ids, new_ids = _action_ids(old), _action_ids(payload)
    prior = old.get("action_access")
    declared = prior.get("actions") if isinstance(prior, dict) else {}
    if not isinstance(declared, dict):
        declared = {}
    preserved = {
        key: scope for key, scope in declared.items()
        if key in old_ids and new_ids.get(key) == old_ids[key] and scope in ACTION_SCOPES
    }
    supplied = payload.get("action_access", {})
    if not isinstance(supplied, dict) or not isinstance(supplied.get("actions", {}), dict):
        raise projects_module.ProjectError("manifest_invalid", "动作范围声明格式错误。")
    if supplied and (type(supplied.get("version")) is not int
                     or supplied.get("version") != ACTION_ACCESS_VERSION or set(supplied) - {"version", "actions"}):
        raise projects_module.ProjectError("manifest_invalid", "动作范围声明版本或字段不受支持。")
    for key, scope in supplied.get("actions", {}).items():
        if key not in new_ids or scope != preserved.get(key, "manual"):
            raise projects_module.ProjectError(
                "not_authorized", "请由制作者在插件卡中选择谁可以使用这项功能，助手不能更改该选择。",
                details={
                    "reason": "author_scope_required", "field": "action_access.actions",
                    "next_action": (
                        "仅调整使用范围时请用户操作插件卡。已有工程先重读 plugin.json，保留本工程的使用范围。"
                        "不要复制其他工程的 action_access。新建工程的 actions 留空，新增或更名动作默认手动。"
                    ),
                },
            )
        preserved[key] = scope
    original = dict(payload)
    _apply_access(payload, preserved)
    return content if original == payload else json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _is_manifest(path: str) -> bool:
    return path.rstrip(". ").casefold() == "plugin.json"


def _text_format(raw: bytes) -> Dict[str, Any]:
    crlf = raw.count(b"\r\n")
    styles = [label for label, present in (
        ("CRLF", crlf), ("LF", raw.count(b"\n") - crlf), ("CR", raw.count(b"\r") - crlf),
    ) if present]
    return {
        "utf8_bom": raw.startswith(b"\xef\xbb\xbf"),
        "newline": "mixed" if len(styles) > 1 else next(iter(styles), "none"),
        "final_newline": raw.endswith((b"\r", b"\n")),
    }


def _edit_text(
    raw: bytes, edits: Sequence[Mapping[str, Any]], append_lines: Sequence[str],
) -> tuple[bytes, int]:
    if not append_lines:
        return apply_literal_edits(raw, edits, max_bytes=projects_module.MAX_TEXT_FILE_BYTES)
    if edits or any(not line.strip() or any(c in line for c in "\r\n\x00") for line in append_lines):
        raise projects_module.ProjectError("invalid_arguments", "追加只接受不含换行符的非空行。")
    text, _ = projects_module.decode_strict_utf8(raw)
    lines = split_lines_keepends(text)
    if [strip_line_ending(line) for line in lines[-len(append_lines):]] == list(append_lines):
        raise projects_module.ProjectError(
            "invalid_arguments", "文件末尾已有相同内容，未重复写入。",
            details={"reason": "already_present", "next_action": "请回读并核对文件末尾，无需重复提交。"},
        )
    terminated = text.endswith(("\n", "\r"))
    newline = "\n"
    for line in reversed(lines):
        ending = line[len(strip_line_ending(line)):]
        if ending:
            newline = ending
            break
    addition = (newline if text and not terminated else "") + newline.join(append_lines)
    if terminated or not text:
        addition += newline
    updated = raw + addition.encode("utf-8")
    if len(updated) > projects_module.MAX_TEXT_FILE_BYTES:
        raise projects_module.ProjectError("limit", "追加后文件超过文本大小上限。")
    return updated, len(append_lines)


def project_activity(runtime: Any, project_id: str) -> Dict[str, Any]:
    """Report verified installation and trial status for one bound project only."""
    state = {"installed": None, "install_status": "未核实", "trial_active": None, "trial_status": "未核实"}
    try:
        info = runtime.installed_project_info(project_id, require_verified=True)
    except (AttributeError, TypeError, RuntimeError):
        info = {}
    if isinstance(info, Mapping) and info.get("plugin_id") == project_id:
        if info.get("installed") is True:
            state.update(installed=True, install_status=f"已安装 {info.get('version') or ''}，启用情况未核实")
        elif info.get("installed") is False:
            state.update(installed=False, install_status="未查到安装记录")
    host = getattr(runtime.projects, "trial", None)
    status = host.status(project_id) if host is not None else None
    if isinstance(status, Mapping) and status.get("plugin_id") == project_id:
        if status.get("active") is True:
            state.update(trial_active=True, trial_status="当前窗口正在试用",
                         trial_version=status.get("version"), trial_digest=status.get("content_sha256"))
        elif status.get("active") is False:
            state.update(trial_active=False, trial_status="当前窗口无试用实例")
    return state


class TrialHost:
    """Adapter around a kernel `TrialManager` (or compatible test double).

    The plugin cannot reach the live `KernelRuntime` through frozen service proxies;
    the main window / integration layer injects the real manager here. Without a
    host the authoring tools still edit/check/selftest projects but hot load
    honestly reports `host_trial_unavailable` instead of pretending success.
    """

    def __init__(self, manager: Any = None) -> None:
        self._manager = manager

    @property
    def available(self) -> bool:
        return self._manager is not None

    def bind(self, manager: Any) -> None:
        self._manager = manager

    def status(self, plugin_id: Optional[str] = None) -> Any:
        if self._manager is None:
            return None
        try:
            value = self._manager.status(plugin_id) if plugin_id is not None else self._manager.status()
        except Exception:
            return None
        if hasattr(value, "to_dict"):
            return value.to_dict()
        return value

    def load(self, project_dir: Path, *, content_sha256: str, plugin_id: str) -> Dict[str, Any]:
        if self._manager is None:
            return _error("host_trial_unavailable",
                          "当前窗口没有接入试用功能。工程已保留，仍可继续修改和检查。")
        try:
            result = self._manager.load(
                project_dir,
                confirmed_content_sha256=content_sha256,
                plugin_id=plugin_id,
            )
        except Exception as exc:  # noqa: BLE001 - 试用失败必须转成回执
            return _error(ErrorCode.ACTIVATION_FAILED.value, f"试用加载失败：{exc}")
        return _receipt(result, plugin_id)

    def reload(self, plugin_id: str, *, content_sha256: str) -> Dict[str, Any]:
        if self._manager is None:
            return _error("host_trial_unavailable",
                          "当前窗口没有接入试用功能，无法更新运行版本。工程已保留，仍可继续修改和检查。")
        try:
            result = self._manager.reload(plugin_id, confirmed_content_sha256=content_sha256)
        except Exception as exc:  # noqa: BLE001
            return _error(ErrorCode.ACTIVATION_FAILED.value, f"热重载失败：{exc}")
        return _receipt(result, plugin_id)

    def restore_previous(self, plugin_id: str) -> Dict[str, Any]:
        if self._manager is None:
            return _error("host_trial_unavailable", "当前进程没有接入内核试用宿主，无法回滚。")
        try:
            result = self._manager.restore_previous(plugin_id)
        except Exception as exc:  # noqa: BLE001
            return _error(ErrorCode.RELOAD_ROLLED_BACK.value, f"回滚失败：{exc}")
        return _receipt(result, plugin_id)

    def end(self, plugin_id: str) -> Dict[str, Any]:
        if self._manager is None:
            return _error("host_trial_unavailable", "当前进程没有接入内核试用宿主。")
        try:
            result = self._manager.end(plugin_id)
        except Exception as exc:  # noqa: BLE001
            return _error(ErrorCode.NOT_AUTHORIZED.value, f"结束试用失败：{exc}")
        return _receipt(result, plugin_id)


def _receipt(result: Any, plugin_id: str) -> Dict[str, Any]:
    if hasattr(result, "to_dict"):
        payload = dict(result.to_dict())
    elif isinstance(result, Mapping):
        payload = dict(result)
    else:
        payload = {"ok": bool(getattr(result, "ok", False)), "code": str(getattr(result, "code", "")),
                   "message": str(getattr(result, "message", ""))}
    payload.setdefault("ok", False)
    payload.setdefault("code", ErrorCode.ACTIVATION_FAILED.value)
    payload.setdefault("message", "")
    payload["plugin_id"] = str(payload.get("plugin_id") or plugin_id)
    payload["error_code"] = "" if payload.get("ok") else str(payload.get("code") or "")
    return payload


class TrialOwner(NamedTuple):
    session_id: str
    caller_id: str
    working_copy: str
    external: bool


class ProjectService:
    """Authoring-mode backend: project files, static check, selftest, gated trial load."""

    def __init__(
        self,
        data_dir: Path,
        *,
        authorization: AuthorizationManager,
        trial_host: Optional[TrialHost] = None,
        selftest_runner: Optional[Callable[..., SelfTestReport]] = None,
        app_version: str = compat_module.KERNEL_APP_VERSION,
        bundled_root: Optional[Path] = None,
        product_manifest_path: Optional[Path] = None,
        memory_mb: int = 2048,
        max_processes: int = 8,
        check_data: Optional[Callable[[], None]] = None,
    ) -> None:
        self.root = Path(data_dir) / "projects"
        self._check_data = check_data
        self.store = projects_module.ProjectStore(self.root, app_version=app_version)
        self.auth = authorization
        self.trial = trial_host if trial_host is not None else TrialHost(None)
        self._run_selftest = selftest_runner or selftest_runner_module.run_selftest
        self.app_version = app_version
        self.bundled_root = bundled_root
        self.product_manifest_path = product_manifest_path
        self.memory_mb = int(memory_mb)
        self.max_processes = int(max_processes)
        self.reports: Dict[str, SelfTestReport] = {}
        self._stale_reports: Dict[str, SelfTestReport] = {}
        self.draft_lock = threading.RLock()
        self.trial_owners: Dict[str, TrialOwner] = {}
        self.pending_trial_switches: Dict[str, tuple] = {}
        self.pending_confirmations: list = []

    def _check_write_location(self) -> None:
        if self._check_data:
            try:
                self._check_data()
            except (OSError, ValueError) as exc:
                raise projects_module.ProjectError(
                    "input_unavailable", "制作工程所在的用户数据目录不可用，请重新定位。"
                ) from exc

    # ------------------------------------------------------------------ 只读查询
    def list_projects(self) -> Dict[str, Any]:
        items = []
        for info in self.store.list():
            items.append(self._info_dict(info))
        return {"ok": True, "projects": items, "projects_directory": str(self.root)}

    def summary(self, project_id: str) -> Dict[str, Any]:
        """读取一个工程的清单和摘要，避免每次写入都遍历其他工程。"""
        try:
            return {"project_id": project_id, **self._info_dict(self.store.get(project_id))}
        except (projects_module.ProjectError, OSError):
            return {"project_id": project_id, "missing": True}

    def find_project(self, name: str) -> Dict[str, Any]:
        matches = [self._info_dict(info) for info in self.store.find(str(name or ""))]
        return {"ok": True, "matches": matches, "count": len(matches)}

    def card_summary(self, project_id: str, *, access: Any = None) -> Dict[str, Any]:
        """仅供本地插件卡。工程、测试报告和当前窗口中的实例可以是三份不同内容。"""
        try:
            info = self.store.get(project_id)
        except (projects_module.ProjectError, OSError):
            return {"project_id": project_id, "missing": True, "trial_version": ""}
        data = self._info_dict(info)
        status = self.trial.status(project_id) or {}
        running = bool(status.get("active"))
        data["trial_version"] = status.get("version", "") if running else ""
        data["trial_digest"] = status.get("content_sha256", "") if running else ""
        data["rollback_available"] = bool(status.get("rollback_available"))
        report = self.reports.get(project_id) or self._stale_reports.get(project_id)
        state = "not_run"
        if report is not None:
            if not info.digest or report.content_sha256 != info.digest or project_id not in self.reports:
                state = "stale"
            else:
                state = "passed" if report.passed else "failed"
        data["test"] = {"state": state, "content_sha256": getattr(report, "content_sha256", "")}
        data["selftest"] = report.to_dict() if hasattr(report, "to_dict") else {}
        try:
            live = access.describe(project_id) if access is not None else {}
        except Exception:
            # 授权服务重载中，不能把清单的期望范围当成已生效的权限。
            live = {}
            access = None
        manifest = info.manifest
        actions = {}
        permissions = set()
        if manifest:
            permissions = set(manifest.permissions)
            ids = (*manifest.contributes.agent_tools, *manifest.contributes.canvas_tools)
            actions.update((key, key) for key in ids)
            actions.update((item.id, item.description or item.id) for item in manifest.extensions.contributes)
        scopes = {}
        for key in dict.fromkeys((*actions, *live)):
            row = dict(live.get(key, {}))
            selected = "manual"
            if manifest and manifest.action_access_version:
                selected = manifest.action_access.get(key, "manual")
            elif row.get("legacy") and key in actions:
                selected = row.get("declared", "manual")
            scopes[key] = {
                **row, "title": row.get("title") or actions.get(key, key),
                "selected": selected, "active": key in live, "editable": key in actions and access is not None,
                "pending": key in live and key in actions and selected != row.get("declared"),
            }
        data["action_scopes"] = scopes
        data["scope_unavailable"] = access is None
        usage = []
        if manifest:
            contributions = manifest.contributes
            if contributions.ui_slots:
                usage.append("界面按钮或面板")
            if contributions.canvas_tools:
                usage.append("画布工具")
            if contributions.page_types:
                usage.append("自定义结果页")
            dims = {"2d": "二维图", "3d": "三维数据", "4d_per_frame": "逐帧数据", "4d": "四维数据"}
            for item in manifest.extensions.contributes:
                usage.extend(dims[dim] for dim in item.applicable_dims if dim in dims)
        data["applicability"] = "、".join(dict.fromkeys(usage)) or "适用页面待确认"
        risk = [
            "读取科研数据" if "read_data" in permissions else "未声明读取科研数据",
            "可以更改工作区页面" if "workspace_write" in permissions else "未声明更改工作区页面",
            "可以写出文件" if permissions & {"export", "write_files", "file_write"} else "未声明写出文件",
        ]
        data["risk"] = "根据插件清单，" + "，".join(risk) + "。这些声明不限制试用代码的实际权限。"
        data["changes"] = (
            "当前编辑的内容与试用版不同。" if running and info.digest != data["trial_digest"]
            else "当前修改已在试用中。" if running else "当前窗口尚未试用此工程。"
        )
        if not info.complete:
            data["next_step"] = "请让助手修正未通过的工程检查。"
        elif state != "passed":
            data["next_step"] = "请让助手用已知结果重新检查计算和界面。"
        elif not running or info.digest != data["trial_digest"]:
            data["next_step"] = "确认后在当前窗口试用本次修改。"
        else:
            data["next_step"] = "可继续描述修改，或结束试用。"
        return data

    def set_action_scope(
        self, project_id: str, action_id: str, scope: str, *, baseline: str, access: Any,
    ) -> Dict[str, Any]:
        """本地制作者确认入口，不注册为 Agent 或 MCP 工具。"""
        if scope not in ACTION_SCOPES or not action_id or not baseline:
            return _error("invalid_params", "请在最新的插件卡上选择功能和使用范围。")
        try:
            if access is None or access.channel() != "manual":
                return _error("not_authorized", "只有本机制作者能在插件卡上调整使用范围。")
            live = access.describe(project_id)
            _, raw, digest = self.store.read_file_bytes_checked(project_id, "plugin.json")
            payload = _manifest_payload(raw)
            keys = _action_ids(payload)
            if action_id not in keys or payload.get("id") != project_id:
                return _error("not_found", "功能已经变更，请刷新插件卡。")
            declared = payload.get("action_access")
            if declared is None:
                choices = {key: row["declared"] for key, row in live.items() if key in keys and row.get("legacy")}
            else:
                choices = dict(declared.get("actions", {}))
            choices[action_id] = scope
            _apply_access(payload, choices)
            check = manifest_module.validate_manifest_payload(
                payload, origin=PluginOrigin.LOCAL_UNSIGNED, app_version=self.app_version
            )
            if not check.ok:
                return _error("manifest_invalid", check.message)
            updated = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

            def change(_old: bytes) -> bytes:
                if self.store.digest(project_id) != baseline:
                    raise projects_module.ProjectError("conflict", "工程已经变更，请重新核对插件卡。")
                current = access.describe(project_id).get(action_id, {}).get("scope", "manual")
                if ACTION_SCOPES.index(scope) < ACTION_SCOPES.index(current):
                    # 先收窄生效范围。若随后写入失败，仍保留较窄的本机限制。
                    access.restrict(project_id, action_id, scope)
                return updated

            self._check_write_location()
            result = self.store.replace_file_with_baseline(
                project_id, "plugin.json", expected_baseline=digest, transform=change, summary="action-scope"
            )
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message, **exc.details)
        except (BandScopeError, ValueError, TypeError, KeyError, OSError, RuntimeError) as exc:
            return _error("not_authorized", f"范围未确认，请刷新插件卡后重试。{exc}")
        self._invalidate_report(project_id, result.project_digest)
        return {
            "ok": True, "message": "选择已保存。请重新检查并试用，实际范围还受本机授权限制。",
            "project": self.card_summary(project_id, access=access),
        }

    def _info_dict(self, info: Any) -> Dict[str, Any]:
        if hasattr(info, "to_dict"):
            data = dict(info.to_dict())
        else:
            data = {}
            for name in getattr(info, "__dataclass_fields__", {}) or {}:
                value = getattr(info, name)
                if name == "manifest":
                    data["manifest_version"] = str(getattr(value, "manifest_version", "") or "")
                    data["version"] = str(getattr(value, "version", "") or "")
                    continue
                if isinstance(value, Path):
                    value = str(value)
                data[name] = value
        data.setdefault("id", getattr(info, "plugin_id", ""))
        data.setdefault("plugin_id", getattr(info, "plugin_id", ""))
        data["project_id"] = data["plugin_id"]
        revisions = self.store.revisions(data["plugin_id"])
        first = revisions[0].summary if revisions else ""
        data["source_label"] = {"import": "从文件夹导入", "create": "助手制作"}.get(first, "本地制作工程")
        if "_draft_" in data["plugin_id"]:
            source = self._draft_source(data["plugin_id"])
            if source:
                data.update(source)
                data["source_label"] = f"来自「{source['source_name']}」的独立草稿"
        data["preview"] = " ".join(str(data.get("description") or "").split())[:160]
        data["status"] = "complete" if data.get("complete") else ("error" if data.get("error") else "incomplete")
        return data

    def project_dir(self, project_id: str) -> Path:
        pid = str(project_id or "").strip()
        return self.root / pid

    def _draft_source(self, pid: str) -> Dict[str, str]:
        # 来源说明只保存在制作目录中，不随插件打包，也不能作为权限凭据。
        try:
            path = self.root / ".drafts" / (pid + ".json")
            if (path.parent.resolve() != self.root.resolve() / ".drafts"
                    or not path.is_file() or path.is_symlink() or path.stat().st_size > 4096):
                return {}
            info = json.loads(path.read_text(encoding="utf-8"))
            return {k: str(info[k]) for k in ("source_project_id", "source_digest", "source_name")}
        except (OSError, ValueError, KeyError, TypeError):
            return {}

    def _remember_trial_owner(self, pid: str, status: Mapping[str, Any]) -> None:
        from .tool_dispatch import current_call_context

        call = current_call_context()
        if call is not None and status.get("active"):
            self.trial_owners[pid] = TrialOwner(
                call.session_id, call.caller_id, status.get("working_copy"), call.mcp_grant is not None,
            )
        else:
            self.trial_owners.pop(pid, None)

    def fork_draft(
        self, name: str, args: Mapping[str, Any], *, check_authority: Callable[[], None],
    ) -> Dict[str, Any]:
        """在内存快照中应用首个修改，确认来源未变后原子导入。绝不调用原工程的写接口。"""
        pid = args["project_id"]
        check_authority()
        files, source_digest = self.store.scan_files(pid)
        rel, _ = projects_module.resolve_safe_relative_path(
            self.project_dir(pid), args["path"], allow_missing=name == "write_project_file"
        )
        if any(part != part.rstrip(" .") for part in rel.split("/")):
            raise projects_module.ProjectError("invalid", "工程路径含歧义，请使用实际文件名。")
        if rel not in files and any(key.casefold() == rel.casefold() for key in files):
            raise projects_module.ProjectError("conflict", "文件名大小写不一致，请重新读取再修改。")
        previous = files.get(rel)
        baseline = args.get("baseline")
        allowed = {source_digest} if name != "edit_project_file" else set()
        if previous is not None:
            allowed.add(projects_module.file_sha256(previous))
        if not baseline or baseline not in allowed:
            raise projects_module.ProjectError("conflict", "原工程或文件已变化，请重新读取内容后再制作草稿。")
        if "plugin.json" not in files:
            raise projects_module.ProjectError("manifest_invalid", "原工程缺少清单，无法确认草稿来源。")
        source = _manifest_payload(files["plugin.json"])
        if source.get("id") != pid:
            raise projects_module.ProjectError("manifest_invalid", "原工程的清单与目录不符。")
        replaced = 0
        if name == "delete_project_file":
            if _is_manifest(rel):
                raise projects_module.ProjectError("not_authorized", "不能删除插件清单。")
            files.pop(rel)
        elif name == "edit_project_file":
            files[rel], replaced = _edit_text(previous, args.get("edits", ()), args.get("append_lines", ()))
        elif name == "write_project_file":
            files[rel] = args["content"].encode("utf-8")
        else:
            raise projects_module.ProjectError("invalid", "只有工程文件修改可以另存草稿。")
        if rel == "plugin.json":
            files[rel] = _authoring_manifest(pid, files[rel].decode("utf-8-sig"), previous).encode("utf-8")
        manifest = _manifest_payload(files["plugin.json"])
        suffix = uuid.uuid4().hex[:12]
        draft = f"{pid[:44]}_draft_{suffix}"
        source_name = str(source.get("name") or pid)[:160]
        manifest["id"] = draft
        manifest["name"] = f"{str(manifest.get('name') or source_name)[:64]} · 草稿 {suffix[:4]}"
        # 只重写清单里归本工程所有的命名空间，不全局替换源码中的同名字符串。
        # 草稿不继承原版的任何助手调用许可，也不复用原版自测或试用句柄。
        extensions = manifest.get("extensions") or {}
        for section in ("defines", "contributes"):
            for item in extensions.get(section, ()):
                for key in ("id", "point"):
                    value = item.get(key)
                    if isinstance(value, str) and value.startswith(pid + ":"):
                        item[key] = draft + value[len(pid):]
        _apply_access(manifest, {})
        files["plugin.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        expected = projects_module.files_digest(files)

        def revalidate() -> None:
            self._check_write_location()
            if self.store.scan_files(pid)[1] != source_digest:
                raise projects_module.ProjectError("conflict", "制作草稿期间原工程已变化，未保存本次修改。")
            check_authority()

        provenance = {"source_project_id": pid, "source_name": source_name, "source_digest": source_digest}
        marker = self.root / ".drafts" / (draft + ".json")
        self._check_write_location()
        with TemporaryDirectory(dir=self.root, prefix=".fork-") as staging:
            for relative, data in files.items():
                dest = Path(staging) / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as stream:
                    stream.write(data)
            marker.parent.mkdir(exist_ok=True)
            if marker.parent.resolve() != self.root.resolve() / ".drafts":
                raise projects_module.ProjectError("invalid", "草稿记录目录不可用。")
            with marker.open("x", encoding="utf-8") as stream:
                json.dump(provenance, stream, ensure_ascii=False)
            try:
                imported = self.store.import_folder(
                    staging, plugin_id=draft, expected_digest=expected, before_publish=revalidate
                )
            except BaseException:
                marker.unlink(missing_ok=True)
                raise
        return {
            "ok": True, "forked_draft": True, "executed": True, "project_id": draft,
            "name": imported.manifest.name, "path": rel, "created": previous is None,
            "file_digest": projects_module.file_sha256(files[rel]) if rel in files else "",
            "project_digest": imported.digest, "digest": imported.digest, **provenance,
            "request_id": str(args.get("request_id") or ""), "replaced_count": replaced,
            "message": f"修改已另存到「{imported.manifest.name}」。原工程和运行版本保持不变，草稿仅供手动使用。",
            "next_action": (
                "本会话已改绑草稿。请读取草稿的清单和新摘要，核对清单、源码和自测里的标识。"
                "使用范围按草稿自身的 action_access 保留，不要从原版复制。"
                "新编号可用 load_project 单独试用，与原编号实例并存。先检查并自测，试用时仍需相应授权。"
            ),
        }

    def exists(self, project_id: str) -> bool:
        return self.project_dir(project_id).is_dir()

    @staticmethod
    def validate_read_range(start_line: Optional[int], end_line: Optional[int]) -> Optional[Dict[str, Any]]:
        """Validate optional ``start_line``/``end_line`` pair; return error receipt or None."""
        if start_line is None and end_line is None:
            return None
        if (type(start_line) is not int or type(end_line) is not int
                or start_line < 1 or end_line < start_line
                or (end_line - start_line + 1) > MAX_READ_RANGE_LINES):
            return _error(
                "invalid_arguments",
                "分段读取参数非法：须同时提供 1 起整数且 1 ≤ start_line ≤ end_line，单次最多 200 行。",
                reason="invalid_value",
                field="end_line" if type(start_line) is int else "start_line",
                executed=False,
            )
        return None

    def scan_project_digest(self, project_id: str) -> Tuple[str, str]:
        """Strictly scan project tree (rejecting symlinks/escapes) and return ``(version, digest)``."""
        info = self.store.get(project_id)
        _files, digest = self.store.scan_files(project_id)
        version = getattr(getattr(info, "manifest", None), "version", "")
        return version, digest

    def read_file_raw_checked(
        self,
        project_id: str,
        path: str,
        *,
        ranged: bool = False,
    ) -> Tuple[str, bytes, str]:
        """Read verified raw bytes and matching SHA-256 once inside the project root."""
        max_bytes = projects_module.MAX_TEXT_FILE_BYTES if ranged else None
        return self.store.read_file_bytes_checked(project_id, path, max_bytes=max_bytes)

    @staticmethod
    def format_read_receipt(
        project_id: str,
        rel: str,
        raw: bytes,
        digest: str,
        *,
        project_digest: str,
        version: str,
        requested_path: str = "",
        start_line: Optional[int] = None,
        end_line: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Build the exact whole-file or ranged read receipt from verified raw bytes."""
        if start_line is None and end_line is None:
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            return {
                "ok": True,
                "project_id": project_id,
                "path": requested_path or rel,
                "content": text,
                **_text_format(raw if isinstance(raw, (bytes, bytearray)) else text.encode("utf-8")),
                "baseline": digest,
                "file_digest": digest,
                "project_digest": project_digest,
                "version": version,
            }
        try:
            text, _has_bom = projects_module.decode_strict_utf8(raw)
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message, executed=False, **exc.details)
        lines = split_lines_keepends(text)
        total_lines = len(lines)
        if total_lines == 0 or start_line > total_lines:
            return _error(
                "invalid_arguments",
                f"起始行 {start_line} 超出文件行数（共 {total_lines} 行）。",
                reason="line_out_of_range",
                field="start_line",
                total_lines=total_lines,
                executed=False,
                next_action="请根据 total_lines 调整读取行范围。",
            )
        req_end = min(end_line, total_lines)
        base = {
            "ok": True,
            "project_id": project_id,
            "path": rel,
            "content": "",
            "baseline": digest,
            "file_digest": digest,
            "project_digest": project_digest,
            "version": version,
            "start_line": start_line,
            "end_line": start_line,
            "total_lines": total_lines,
            "truncated": False,
            "next_line": None,
            **_text_format(raw),
        }
        kept: list = []
        for idx in range(start_line - 1, req_end):
            candidate_lines = kept + [lines[idx]]
            actual_end = start_line + len(candidate_lines) - 1
            truncated = actual_end < req_end
            next_line = (actual_end + 1) if actual_end < total_lines else None
            probe = dict(
                base,
                content="".join(candidate_lines),
                end_line=actual_end,
                truncated=truncated,
                next_line=next_line,
            )
            if compact_json_bytes(probe) > MAX_RECEIPT_BYTES:
                if not kept:
                    return _error(
                        "limit",
                        "起始单行超过 32 KiB 回执上限，无法完整返回。",
                        reason="line_too_long",
                        field="start_line",
                        total_lines=total_lines,
                        executed=False,
                        next_action="请改用搜索定位或缩小读取范围。",
                    )
                break
            kept = candidate_lines
        actual_end = start_line + len(kept) - 1
        truncated = actual_end < req_end
        next_line = (actual_end + 1) if actual_end < total_lines else None
        base.update(
            content="".join(kept),
            end_line=actual_end,
            truncated=truncated,
            next_line=next_line,
        )
        return base

    def read_file(
        self,
        project_id: str,
        path: str,
        *,
        start_line: Optional[int] = None,
        end_line: Optional[int] = None,
    ) -> Dict[str, Any]:
        range_err = self.validate_read_range(start_line, end_line)
        if range_err is not None:
            return range_err
        ranged = start_line is not None or end_line is not None
        try:
            info = self.store.get(project_id)
            rel, raw, digest = self.read_file_raw_checked(project_id, path, ranged=ranged)
            project_digest = self.store.digest(project_id)
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message, executed=False, **exc.details)
        version = getattr(getattr(info, "manifest", None), "version", "")
        return self.format_read_receipt(
            project_id,
            rel,
            raw,
            digest,
            project_digest=project_digest,
            version=version,
            requested_path=path,
            start_line=start_line,
            end_line=end_line,
        )

    def search_files(
        self,
        project_id: str,
        query: str,
        *,
        regex: bool = False,
        path: Optional[str] = None,
        context_lines: int = 1,
        max_results: int = 20,
        offset: int = 0,
        cancel_token: Any = None,
        deadline: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> Dict[str, Any]:
        if "\n" in query or "\r" in query or not query.strip() or len(query) > 256:
            return _error(
                "invalid_arguments",
                "query 必须为 1–256 个字符的非空白单行文本。",
                reason="invalid_value",
                field="query",
                executed=False,
            )
        try:
            matcher = compile_line_matcher(query, regex=bool(regex))
        except RegexCompileError as exc:
            return _error(
                "invalid_arguments",
                str(exc),
                reason="invalid_regex",
                field="query",
                executed=False,
                next_action="请修正正则表达式（不支持跨行、环视、反向引用或内联标志），或改用字面搜索。",
            )
        if regex and deadline is None:
            deadline = clock() + DEFAULT_REGEX_BUDGET_S

        skipped = {"non_text": 0, "oversized": 0}
        try:
            if path:
                rel, raw, fdigest = self.store.read_file_bytes_checked(
                    project_id, path, max_bytes=projects_module.MAX_TEXT_FILE_BYTES
                )
                # Ensure strict UTF-8 / no NUL for explicit single-file search.
                projects_module.decode_strict_utf8(raw)
                candidates = [(rel, raw)]
                project_digest = self.store.digest(project_id)
            else:
                files, project_digest = self.store.scan_files(project_id)
                candidates = sorted(files.items(), key=lambda item: item[0])
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message, executed=False, **exc.details)

        matches: list = []
        seen_hits = 0
        truncated = False
        next_offset: Optional[int] = None

        base = {
            "ok": True,
            "project_id": project_id,
            "matches": [],
            "project_digest": project_digest,
            "skipped": skipped,
            "truncated": False,
            "next_offset": None,
        }

        try:
            for rel, raw in candidates:
                if cancel_requested(cancel_token):
                    return _error("cancelled", "搜索已取消。", executed=False)
                if len(raw) > projects_module.MAX_TEXT_FILE_BYTES:
                    skipped["oversized"] += 1
                    continue
                try:
                    text, _has_bom = projects_module.decode_strict_utf8(raw)
                except projects_module.ProjectError:
                    skipped["non_text"] += 1
                    continue
                fdigest = projects_module.file_sha256(raw)
                raw_lines = split_lines_keepends(text)
                plain_lines = [strip_line_ending(item) for item in raw_lines]
                for idx, line_text in enumerate(plain_lines):
                    span = matcher.search_line(
                        line_text,
                        deadline=deadline,
                        cancel_token=cancel_token,
                        clock=clock,
                    )
                    if span is None:
                        continue
                    if seen_hits < offset:
                        seen_hits += 1
                        continue
                    if len(matches) >= max_results:
                        truncated = True
                        next_offset = offset + len(matches)
                        break
                    start_ctx = max(0, idx - context_lines)
                    end_ctx = min(len(plain_lines), idx + context_lines + 1)
                    snippet_lines = []
                    for cidx in range(start_ctx, end_ctx):
                        if cidx == idx:
                            snippet_lines.append(crop_line(plain_lines[cidx], span[0], span[1], MAX_CONTEXT_LINE_CHARS))
                        else:
                            snippet_lines.append(crop_line(plain_lines[cidx], None, None, MAX_CONTEXT_LINE_CHARS))
                    record = {
                        "path": rel,
                        "line": idx + 1,
                        "column": span[0] + 1,
                        "snippet": "\n".join(snippet_lines),
                        "file_digest": fdigest,
                    }
                    probe = dict(
                        base,
                        matches=matches + [record],
                        skipped=skipped,
                        truncated=True,
                        next_offset=offset + len(matches) + 1,
                    )
                    if compact_json_bytes(probe) > MAX_RECEIPT_BYTES:
                        truncated = True
                        next_offset = offset + len(matches)
                        break
                    matches.append(record)
                    seen_hits += 1
                if truncated:
                    break
        except RegexTimeout:
            return _error(
                "timeout",
                "正则搜索超过时间预算，已中止且未返回部分结果。",
                reason="regex_timeout",
                executed=False,
                next_action="请简化正则表达式、指定 path 限定单文件，或改用字面搜索。",
            )
        except RegexCancelled:
            return _error("cancelled", "搜索已取消。", executed=False)

        return {
            "ok": True,
            "project_id": project_id,
            "matches": matches,
            "project_digest": project_digest,
            "skipped": skipped,
            "truncated": truncated,
            "next_offset": next_offset,
        }

    def check_append_layout(self, args: Mapping[str, Any], line: str) -> Optional[Dict[str, Any]]:
        """Reject only a known literal append that would change surrounding newlines."""
        if not line or args.get("append_lines"):
            return None
        try:
            _, raw, digest = self.store.read_file_bytes_checked(
                args["project_id"], args["path"], max_bytes=projects_module.MAX_TEXT_FILE_BYTES,
            )
            if args.get("baseline") != digest:
                return None  # The normal write path reports stale or missing baselines.
            expected, _ = _edit_text(raw, (), (line,))
            if "content" in args:
                candidate = args["content"].encode("utf8")
            else:
                candidate, _ = _edit_text(raw, args["edits"], ())
            if candidate == expected:
                return None
            body = raw.decode("utf-8-sig").rstrip("\r\n")
            actual = candidate.decode("utf-8-sig")
            if actual.startswith(body) and actual[len(body):].strip("\r\n") == line:
                return _error(
                    "invalid_arguments", "本次只在文件末尾追加原文，拟写内容还会改变空行或文件换行方式。",
                    reason="append_layout_changed", field="content" if "content" in args else "edits",
                    executed=False, next_action="保持当前基线，用 edit_project_file 的 append_lines 追加指定行。",
                )
        except (OSError, UnicodeError, projects_module.ProjectError):
            # Invalid file paths, edits and encodings retain their normal diagnostics.
            return None
        return None

    def edit_file(
        self,
        project_id: str,
        path: str,
        baseline: str,
        edits: Sequence[Mapping[str, Any]],
        *,
        append_lines: Sequence[str] = (),
        request_id: str = "",
        before_commit: Optional[Callable[[str, str, str], None]] = None,
    ) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        rel = str(path or "")
        if not self.exists(pid):
            return _error("not_found", f"找不到插件工程「{pid}」。", executed=False)
        replaced_box = [0]

        def _transform(old_bytes: bytes) -> bytes:
            new_bytes, count = _edit_text(old_bytes, edits, append_lines)
            if _is_manifest(rel):
                new_bytes = _authoring_manifest(pid, new_bytes.decode("utf-8-sig"), old_bytes).encode("utf-8")
            replaced_box[0] = count
            return new_bytes

        try:
            self._check_write_location()
            result = self.store.replace_file_with_baseline(
                pid,
                rel,
                expected_baseline=str(baseline),
                transform=_transform,
                summary="edit",
                max_bytes=projects_module.MAX_TEXT_FILE_BYTES,
                before_commit=before_commit,
            )
        except projects_module.ProjectError as exc:
            if exc.code == "write_unknown":
                details = {
                    "project_id": pid,
                    "path": rel,
                    "request_id": str(request_id or ""),
                    **exc.details,
                }
                return _error("write_unknown", exc.message, **details)
            return _error(exc.code, exc.message, executed=False, **exc.details)
        self._invalidate_report(pid, result.project_digest)
        return {
            "ok": True,
            "project_id": pid,
            "path": result.relative,
            "replaced_count": replaced_box[0],
            "file_digest": result.digest,
            "project_digest": result.project_digest,
            "revision": result.revision,
            "request_id": str(request_id or ""),
        }

    def diff(self, project_id: str, path: Optional[str] = None) -> Dict[str, Any]:
        try:
            text = self.store.diff(project_id, path or None)
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message, **exc.details)
        return {"ok": True, "project_id": project_id, "diff": text}

    def check(self, project_id: str) -> Dict[str, Any]:
        try:
            result = self.store.check(project_id)
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message, **exc.details)
        payload = result.to_dict()
        payload.setdefault("ok", bool(result.ok))
        payload["project_id"] = project_id
        manifest = getattr(result, "manifest", None)
        payload["version"] = str(getattr(manifest, "version", "") or "")
        payload["error_code"] = "" if payload.get("ok") else ErrorCode.MANIFEST_INVALID.value
        return payload

    # ------------------------------------------------------------------ 写入
    def write_file(
        self,
        project_id: str,
        path: str,
        content: str,
        baseline: str = "",
        *,
        fix_of: str = "",
        request_id: str = "",
    ) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        rel = str(path or "").strip()
        exists = self.exists(pid)
        if not exists:
            if rel != "plugin.json" or str(baseline or "") != "":
                return _error("not_found", f"找不到插件工程「{pid}」。创建新工程时只能写 plugin.json 且 baseline 为空串。",
                              executed=False)
            return self._create_project(pid, content)
        try:
            if _is_manifest(rel):
                rel = "plugin.json"
                _, previous, digest = self.store.read_file_bytes_checked(pid, rel)
                content = _authoring_manifest(pid, content, previous)
                baseline = baseline or digest
            self._check_write_location()
            result = self.store.write_file(
                pid, rel, content, baseline_digest=baseline if baseline else None,
                summary=("fix:" + str(fix_of)) if fix_of else "write",
            )
        except projects_module.ProjectError as exc:
            if exc.code == "write_unknown":
                return _error("write_unknown", exc.message, **exc.details)
            return _error(exc.code, exc.message, executed=False, **exc.details)
        self._invalidate_report(pid, result.project_digest)
        return {
            "ok": True,
            "project_id": pid,
            "path": rel,
            "created": bool(result.created),
            "file_digest": result.digest,
            "digest": result.project_digest,
            "project_digest": result.project_digest,
            "revision": result.revision,
        }

    def _create_project(self, project_id: str, content: str) -> Dict[str, Any]:
        try:
            content = _authoring_manifest(project_id, content)
            payload = json.loads(content)
            self._check_write_location()
            written = self.store.create_from_manifest(project_id, content)
        except projects_module.ProjectError as exc:
            if exc.code == "write_unknown":
                return _error("write_unknown", exc.message, **exc.details)
            return _error(exc.code, exc.message, executed=False, **exc.details)
        return {
            "ok": True,
            "project_id": project_id,
            "path": "plugin.json",
            "created": True,
            "version": payload["version"],
            "file_digest": written.digest,
            "digest": written.project_digest,
            "project_digest": written.project_digest,
            "revision": written.revision,
        }

    def delete_file(self, project_id: str, path: str, baseline: str = "", *, request_id: str = "") -> Dict[str, Any]:
        if _is_manifest(path):
            return _error("not_authorized", "不能删除清单。请直接修改插件说明或功能。", executed=False)
        try:
            self._check_write_location()
            result = self.store.delete_file(project_id, path, baseline_digest=baseline if baseline else None)
        except projects_module.ProjectError as exc:
            if exc.code == "write_unknown":
                return _error("write_unknown", exc.message, **exc.details)
            return _error(exc.code, exc.message, executed=False, **exc.details)
        self._invalidate_report(project_id, result.project_digest)
        return {
            "ok": True,
            "project_id": project_id,
            "path": path,
            "digest": result.project_digest,
            "project_digest": result.project_digest,
            "revision": result.revision,
        }

    # ------------------------------------------------------------------ 自测
    def _invalidate_report(self, pid: str, digest: str) -> None:
        report = self.reports.get(pid)
        if report is not None and report.content_sha256 != digest:
            self._stale_reports[pid] = self.reports.pop(pid)

    def run_selftest(self, project_id: str, *, timeout: float = 45.0) -> SelfTestReport:
        pid = str(project_id or "").strip()
        project_dir = self.project_dir(pid)
        kwargs: Dict[str, Any] = {
            "plugin_id": pid,
            "timeout": float(timeout),
            "memory_mb": int(self.memory_mb),
            "max_processes": int(self.max_processes),
        }
        if self.bundled_root is not None:
            kwargs["bundled_root"] = self.bundled_root
        if self.product_manifest_path is not None:
            kwargs["product_manifest_path"] = self.product_manifest_path
        try:
            report = self._run_selftest(project_dir, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 调度器异常转为失败报告
            digest = ""
            try:
                digest = projects_module.compute_tree_digest(project_dir)
            except Exception:
                pass
            report = SelfTestReport(
                project_id=pid,
                content_sha256=digest,
                numeric_passed=False,
                interaction_passed=False,
                static_check_passed=False,
                details={"error": f"自测调度失败：{exc}"},
            )
        if not isinstance(report, SelfTestReport):
            report = SelfTestReport(
                project_id=pid,
                content_sha256=str(getattr(report, "content_sha256", "")),
                numeric_passed=bool(getattr(report, "numeric_passed", False)),
                interaction_passed=bool(getattr(report, "interaction_passed", False)),
                static_check_passed=bool(getattr(report, "static_check_passed", False)),
            )
        self.reports[pid] = report
        self._stale_reports.pop(pid, None)
        self.auth.record_selftest(report)
        return report

    def test_project(self, project_id: str, *, timeout: float = 45.0) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        if not self.exists(pid):
            return _error("not_found", f"找不到插件工程「{pid}」。")
        report = self.run_selftest(pid, timeout=timeout)
        payload = report.to_dict()
        payload["ok"] = bool(report.passed)
        payload["error_code"] = "" if report.passed else ErrorCode.SELFTEST_FAILED.value
        return payload

    # ------------------------------------------------------------------ 三档授权热加载
    def _gate(
        self,
        op_class: AuthorizationClass,
        project_id: str,
        confirmed_content_sha256: str,
        *,
        confirm_callback: Optional[Callable[[Mapping[str, Any]], bool]] = None,
    ) -> Dict[str, Any]:
        check = self.check(project_id)
        if not check.get("ok"):
            check.setdefault("error_code", ErrorCode.SELFTEST_FAILED.value)
            return check
        digest = str(check.get("digest") or check.get("content_digest") or "")
        if confirmed_content_sha256 and str(confirmed_content_sha256) != digest:
            return _error("content_changed",
                          "工程内容在确认之后发生变化，已拒绝加载；请重新检查并自测。",
                          content_sha256=digest)
        report = self.reports.get(project_id)
        evidence = self.auth.evidence_for(project_id)
        if report is not None and str(report.content_sha256 or "") != digest:
            # 工程变了：旧报告作废，不能当作当前摘要的证据。
            report = None
            evidence = None
        if report is not None:
            evidence = SelftestEvidence.from_report(report)
        decision = self.auth.decide_project(
            op_class, project_id, content_sha256=digest, report=report, human_confirmed=False
        )
        human_confirmed = False
        if not decision.allowed:
            blocked = decision.receipt
            if blocked.code == ErrorCode.SELFTEST_REQUIRED.value:
                return _error(ErrorCode.SELFTEST_REQUIRED.value, blocked.message,
                              decision=decision.to_dict(), content_sha256=digest)
            if blocked.code == ErrorCode.CONFIRMATION_REQUIRED.value:
                prompt = {
                    "kind": "plugin_trial_confirm",
                    "op_class": op_class.value,
                    "project_id": project_id,
                    "level": self.auth.level_value(),
                    "content_sha256": digest,
                    "decision": decision.to_dict(),
                    "message": blocked.message,
                }
                if confirm_callback is not None:
                    try:
                        human_confirmed = bool(confirm_callback(prompt))
                    except Exception:
                        human_confirmed = False
                if not human_confirmed:
                    self.pending_confirmations.append(prompt)
                    return _error(ErrorCode.CONFIRMATION_REQUIRED.value, blocked.message,
                                  decision=decision.to_dict(), content_sha256=digest,
                                  requires_ui_confirm=True)
                decision = self.auth.decide_project(
                    op_class, project_id, content_sha256=digest, report=report, human_confirmed=True
                )
            else:
                return _error(blocked.code, blocked.message, decision=decision.to_dict(),
                              content_sha256=digest)
        if not decision.allowed:
            return _error(ErrorCode.NOT_AUTHORIZED.value, "当前授权档位不允许本次热加载。",
                          decision=decision.to_dict(), content_sha256=digest)
        return {"ok": True, "digest": digest, "decision": decision.to_dict(),
                "evidence": evidence, "check": check, "human_confirmed": human_confirmed}

    def load_project(
        self,
        project_id: str,
        confirmed_content_sha256: str = "",
        *,
        confirm_callback: Optional[Callable[[Mapping[str, Any]], bool]] = None,
        before_trial: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        if not self.exists(pid):
            return _error("not_found", f"找不到插件工程「{pid}」。")
        gate = self._gate(AuthorizationClass.FIRST_LOAD, pid, confirmed_content_sha256,
                          confirm_callback=confirm_callback)
        if not gate.get("ok"):
            return gate
        if before_trial is not None:
            before_trial()
        result = self.trial.load(self.project_dir(pid), content_sha256=gate["digest"], plugin_id=pid)
        if result.get("ok"):
            status = result.get("status") or {}
            self._remember_trial_owner(pid, status)
            version = str(status.get("version") or gate["check"].get("version") or "") if isinstance(status, Mapping) else ""
            banner = self.auth.note_loaded(
                pid, version, gate["digest"],
                rollback_available=bool((status or {}).get("rollback_available", False)) if isinstance(status, Mapping) else False,
                source="trial",
            )
            result["banner"] = banner
            result["decision"] = gate["decision"]
            result["content_sha256"] = gate["digest"]
            return result
        self._refresh_trial_after_failure(pid, result, "试用加载失败")
        result["decision"] = gate["decision"]
        return result

    def reload_project(
        self,
        project_id: str,
        confirmed_content_sha256: str = "",
        *,
        confirm_callback: Optional[Callable[[Mapping[str, Any]], bool]] = None,
        before_trial: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        if not self.exists(pid):
            return _error("not_found", f"找不到插件工程「{pid}」。")
        gate = self._gate(AuthorizationClass.RELOAD, pid, confirmed_content_sha256,
                          confirm_callback=confirm_callback)
        if not gate.get("ok"):
            return gate
        if before_trial is not None:
            before_trial()
        result = self.trial.reload(pid, content_sha256=gate["digest"])
        if result.get("ok"):
            status = result.get("status") or {}
            self._remember_trial_owner(pid, status)
            version = str(status.get("version") or gate["check"].get("version") or "") if isinstance(status, Mapping) else ""
            banner = self.auth.note_loaded(
                pid, version, gate["digest"],
                rollback_available=bool(status.get("rollback_available", False)) if isinstance(status, Mapping) else False,
                source="trial-reload",
            )
            result["banner"] = banner
            result["decision"] = gate["decision"]
            result["content_sha256"] = gate["digest"]
            return result
        self._refresh_trial_after_failure(pid, result, "热重载失败")
        result["decision"] = gate["decision"]
        return result

    def _refresh_trial_after_failure(self, pid: str, result: Dict[str, Any], fallback: str) -> None:
        # 内核已完成本次失败恢复。previous_copy 留给用户主动撤回一次成功的修改。
        status = self.trial.status(pid)
        if isinstance(status, Mapping):
            result["status"] = dict(status)
        else:
            status = result.get("status") or {}
        active = bool(status.get("active"))
        version = str(status.get("version") or "") if active else ""
        digest = str(status.get("content_sha256") or "") if active else ""
        message = str(result.get("message") or fallback)
        if active:
            message += f" 当前仍在试用 v{version}，制作工程中的修改已保留。"
        elif status:
            message += " 当前没有运行中的试用版本，制作工程已保留。"
        result["message"] = message
        result["content_sha256"] = digest
        gate = self.auth.gate_for(pid)
        gate.version = version
        gate.content_sha256 = digest
        gate.rollback_available = bool(status.get("rollback_available"))
        result["banner"] = self.auth.note_failed(
            pid, message, rolled_back=bool(active and result.get("restored_previous"))
        )
        gate.loaded = active

    def rollback_project(self, project_id: str) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        result = self.trial.restore_previous(pid)
        if result.get("ok"):
            status = self.trial.status(pid) or result.get("status") or {}
            self._remember_trial_owner(pid, status)
            if status.get("active"):
                result["status"] = dict(status)
                result["content_sha256"] = status["content_sha256"]
                self.auth.note_loaded(
                    pid, status["version"], status["content_sha256"],
                    rollback_available=bool(status.get("rollback_available")),
                )
            result["banner"] = self.auth.note_rolled_back(pid)
        else:
            self._refresh_trial_after_failure(pid, result, "回退试用版本失败")
        return result

    def end_project(self, project_id: str) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        result = self.trial.end(pid)
        if result.get("ok"):
            self.trial_owners.pop(pid, None)
            self.auth.note_ended(pid)
        return result

    def end_trial_if_active(self, project_id: str) -> bool:
        """若该工程当前存在试用记录则先结束试用（用于删除或卸载前释放运行态）。"""
        pid = str(project_id or "").strip()
        if not pid or not self.trial.available:
            return False
        status = self.trial.status(pid)
        active = False
        if isinstance(status, Mapping):
            active = bool(status.get("active")) or bool(status.get("working_copy"))
        if not active:
            return False
        result = self.trial.end(pid)
        if result.get("ok"):
            self.trial_owners.pop(pid, None)
            self.auth.note_ended(pid)
            return True
        return False

    def remove_project(self, project_id: str) -> Dict[str, Any]:
        """删除工程目录、修订快照与索引项，并清理本机试用/自测内存状态。

        仅面向用户 UI 显式操作，不注册为模型可调用工具。
        """
        pid = str(project_id or "").strip()
        if not pid:
            return _error("invalid", "工程 ID 不能为空。")
        self.end_trial_if_active(pid)
        try:
            self._check_write_location()
            self.store.remove(pid)
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message)
        except OSError as exc:
            return _error(ErrorCode.INPUT_UNAVAILABLE.value, f"删除插件工程目录失败：{exc}")
        self.reports.pop(pid, None)
        self._stale_reports.pop(pid, None)
        if "_draft_" in pid and self._draft_source(pid):
            try:
                (self.root / ".drafts" / (pid + ".json")).unlink(missing_ok=True)
            except OSError as exc:
                return _error("write_unknown", f"工程已删除，但草稿来源记录未能清理：{exc}",
                              partial=True, executed=True, project_id=pid)
        self.auth.note_ended(pid)
        return {"ok": True, "project_id": pid}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping):
            return
        reports = state.get("reports")
        if isinstance(reports, Mapping):
            # 自测报告不跨进程持久化细节，只恢复状态快照里的键供展示。
            self._restored_report_keys = list(reports)
        self._restored_state = dict(state) if isinstance(state, Mapping) else {}

    def export_state(self) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "reports": {key: {"passed": bool(value.passed),
                              "content_sha256": value.content_sha256}
                        for key, value in self.reports.items()},
            "pending_confirmations": len(self.pending_confirmations),
        }


__all__ = ["ProjectService", "TrialHost"]
