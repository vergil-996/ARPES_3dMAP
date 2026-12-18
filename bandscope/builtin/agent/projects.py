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
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

from bandscope.contracts.agent import AuthorizationClass, SelfTestReport
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import PluginOrigin
from bandscope.kernel import compat as compat_module
from bandscope.kernel import manifest as manifest_module
from bandscope.kernel import projects as projects_module
from bandscope.kernel import selftest_runner as selftest_runner_module
from bandscope.kernel.policy import SelftestEvidence

from .auth import AuthorizationManager


def _error(code: str, message: str, **details: Any) -> Dict[str, Any]:
    payload = {"ok": False, "error_code": code, "message": message}
    payload.update(details)
    return payload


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
                          "当前进程没有接入内核试用宿主，无法热加载插件；工程已保存并通过自测。")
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
                          "当前进程没有接入内核试用宿主，无法热重载插件。")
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
    ) -> None:
        self.root = Path(data_dir) / "projects"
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
        self.pending_confirmations: list = []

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
        data["status"] = "complete" if data.get("complete") else ("error" if data.get("error") else "incomplete")
        return data

    def project_dir(self, project_id: str) -> Path:
        pid = str(project_id or "").strip()
        return self.root / pid

    def exists(self, project_id: str) -> bool:
        return self.project_dir(project_id).is_dir()

    def read_file(self, project_id: str, path: str) -> Dict[str, Any]:
        try:
            info = self.store.get(project_id)
            data = self.store.read_file(project_id, path)
            digest = self.store.file_digest(project_id, path)
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message, **exc.details)
        text = data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else str(data)
        return {
            "ok": True,
            "project_id": project_id,
            "path": path,
            "content": text,
            "baseline": digest,
            "file_digest": digest,
            "project_digest": self.store.digest(project_id),
            "version": getattr(getattr(info, "manifest", None), "version", ""),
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
                return _error("not_found", f"找不到插件工程「{pid}」。创建新工程时只能写 plugin.json 且 baseline 为空串。")
            return self._create_project(pid, content)
        try:
            result = self.store.write_file(
                pid, rel, content, baseline_digest=baseline if baseline else None,
                summary=("fix:" + str(fix_of)) if fix_of else "write",
            )
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message, **exc.details)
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
            payload = json.loads(str(content or ""))
        except (TypeError, ValueError) as exc:
            return _error(ErrorCode.MANIFEST_INVALID.value, f"plugin.json 不是有效 JSON：{exc}")
        if isinstance(payload, Mapping) and payload.get("id") != project_id:
            return _error(ErrorCode.MANIFEST_INVALID.value,
                          f"plugin.json 的 id 必须等于 {project_id!r}。")
        validated = manifest_module.validate_manifest_payload(
            payload, origin=PluginOrigin.LOCAL_UNSIGNED, app_version=self.app_version
        )
        if not validated.ok or validated.manifest is None:
            problems = list(validated.problems or ()) or [validated.message]
            return _error(ErrorCode.MANIFEST_INVALID.value,
                          "插件清单未通过静态校验：" + "；".join(problems[:4]),
                          problems=problems[:8])
        try:
            self.store.create(project_id, name=str(payload.get("name") or project_id))
            base_digest = self.store.digest(project_id)
            written = self.store.write_file(
                project_id, "plugin.json", content, baseline_digest=base_digest, summary="create"
            )
            manifest = validated.manifest
            module_part, symbol_part = manifest_module.split_entry_point(manifest)
            entry_rel = module_part.replace(".", "/") + ".py"
            entry_path = self.project_dir(project_id) / entry_rel
            if not entry_path.is_file():
                entry_path.parent.mkdir(parents=True, exist_ok=True)
                entry_source = (
                    "# -*- coding: utf-8 -*-\n"
                    "from bandscope.contracts.plugin import BandScopePlugin\n\n\n"
                    "class " + symbol_part + "(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        pass\n"
                )
                entry_path.write_text(entry_source, encoding="utf-8", newline="\n")
                written = self.store.write_file(
                    project_id, entry_rel, entry_source,
                    baseline_digest=self.store.digest(project_id), summary="create-entry",
                )
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message, **exc.details)
        return {
            "ok": True,
            "project_id": project_id,
            "path": "plugin.json",
            "created": True,
            "version": manifest.version,
            "file_digest": written.digest,
            "digest": written.project_digest,
            "project_digest": written.project_digest,
            "revision": written.revision,
        }

    def delete_file(self, project_id: str, path: str, baseline: str = "", *, request_id: str = "") -> Dict[str, Any]:
        try:
            result = self.store.delete_file(project_id, path, baseline_digest=baseline if baseline else None)
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message, **exc.details)
        return {
            "ok": True,
            "project_id": project_id,
            "path": path,
            "digest": result.project_digest,
            "project_digest": result.project_digest,
            "revision": result.revision,
        }

    # ------------------------------------------------------------------ 自测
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
    ) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        if not self.exists(pid):
            return _error("not_found", f"找不到插件工程「{pid}」。")
        gate = self._gate(AuthorizationClass.FIRST_LOAD, pid, confirmed_content_sha256,
                          confirm_callback=confirm_callback)
        if not gate.get("ok"):
            return gate
        result = self.trial.load(self.project_dir(pid), content_sha256=gate["digest"], plugin_id=pid)
        if result.get("ok"):
            status = result.get("status") or {}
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
        self.auth.note_failed(pid, str(result.get("message") or "试用加载失败"))
        result["decision"] = gate["decision"]
        return result

    def reload_project(
        self,
        project_id: str,
        confirmed_content_sha256: str = "",
        *,
        confirm_callback: Optional[Callable[[Mapping[str, Any]], bool]] = None,
    ) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        if not self.exists(pid):
            return _error("not_found", f"找不到插件工程「{pid}」。")
        gate = self._gate(AuthorizationClass.RELOAD, pid, confirmed_content_sha256,
                          confirm_callback=confirm_callback)
        if not gate.get("ok"):
            return gate
        result = self.trial.reload(pid, content_sha256=gate["digest"])
        if result.get("ok"):
            status = result.get("status") or {}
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
        # 重载失败时内核保留旧实例；再尝试恢复上一份成功副本（若可用）。
        rolled = self.trial.restore_previous(pid)
        if rolled.get("ok"):
            result["restored_previous"] = True
        self.auth.note_failed(pid, str(result.get("message") or "热重载失败"),
                              rolled_back=bool(rolled.get("ok")))
        result["decision"] = gate["decision"]
        return result

    def rollback_project(self, project_id: str) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        result = self.trial.restore_previous(pid)
        if result.get("ok"):
            result["banner"] = self.auth.note_rolled_back(pid)
        return result

    def end_project(self, project_id: str) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        result = self.trial.end(pid)
        if result.get("ok"):
            self.auth.note_ended(pid)
        return result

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
