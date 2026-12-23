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
import time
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

    def edit_file(
        self,
        project_id: str,
        path: str,
        baseline: str,
        edits: Sequence[Mapping[str, Any]],
        *,
        request_id: str = "",
        before_commit: Optional[Callable[[str, str, str], None]] = None,
    ) -> Dict[str, Any]:
        pid = str(project_id or "").strip()
        rel = str(path or "")
        if not self.exists(pid):
            return _error("not_found", f"找不到插件工程「{pid}」。", executed=False)
        replaced_box = [0]

        def _transform(old_bytes: bytes) -> bytes:
            new_bytes, count = apply_literal_edits(
                old_bytes, edits, max_bytes=projects_module.MAX_TEXT_FILE_BYTES
            )
            replaced_box[0] = count
            return new_bytes

        try:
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
        old_report = self.reports.get(pid)
        if old_report is not None and str(old_report.content_sha256 or "") != result.project_digest:
            self.reports.pop(pid, None)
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
            result = self.store.write_file(
                pid, rel, content, baseline_digest=baseline if baseline else None,
                summary=("fix:" + str(fix_of)) if fix_of else "write",
            )
        except projects_module.ProjectError as exc:
            if exc.code == "write_unknown":
                return _error("write_unknown", exc.message, **exc.details)
            return _error(exc.code, exc.message, executed=False, **exc.details)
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
            return _error(ErrorCode.MANIFEST_INVALID.value, f"plugin.json 不是有效 JSON：{exc}", executed=False)
        if isinstance(payload, Mapping) and payload.get("id") != project_id:
            return _error(ErrorCode.MANIFEST_INVALID.value,
                          f"plugin.json 的 id 必须等于 {project_id!r}。",
                          executed=False)
        validated = manifest_module.validate_manifest_payload(
            payload, origin=PluginOrigin.LOCAL_UNSIGNED, app_version=self.app_version
        )
        if not validated.ok or validated.manifest is None:
            problems = list(validated.problems or ()) or [validated.message]
            return _error(ErrorCode.MANIFEST_INVALID.value,
                          "插件清单未通过静态校验：" + "；".join(problems[:4]),
                          problems=problems[:8],
                          executed=False,
                          next_action="请根据 problems 修正 plugin.json 后重新写入，当前尚未创建工程或写入文件。")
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
            if exc.code == "write_unknown":
                return _error("write_unknown", exc.message, **exc.details)
            return _error(exc.code, exc.message, executed=False, **exc.details)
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
            if exc.code == "write_unknown":
                return _error("write_unknown", exc.message, **exc.details)
            return _error(exc.code, exc.message, executed=False, **exc.details)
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
            self.store.remove(pid)
        except projects_module.ProjectError as exc:
            return _error(exc.code, exc.message)
        except OSError as exc:
            return _error(ErrorCode.INPUT_UNAVAILABLE.value, f"删除插件工程目录失败：{exc}")
        self.reports.pop(pid, None)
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
