# -*- coding: utf-8 -*-
"""核心基础服务提供者选择、显式切换校验与持久化。

``core_providers`` 只能由用户在设置页显式确认后修改（``op_class =
REPLACE_CORE_PROVIDER`` 在所有授权档位都强制界面点击）。插件与 Agent 调用本模块
的切换入口一律返回 ``not_authorized``；内核在崩溃恢复时通过 ``reset_after_failure``
自动清回默认提供者。
"""
from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.agent import AuthorizationClass, AuthorizationDecision, authorization_decision, AuthorizationLevel
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import PluginManifestV2, ServiceRole
from bandscope.kernel import compat as compat_module
from bandscope.kernel import policy as policy_module

CONFIG_FILENAME = "config.json"


@dataclass(frozen=True)
class ProviderSwitchReceipt:
    ok: bool
    code: str
    message: str
    service_id: str = ""
    plugin_id: str = ""
    previous_provider: str = ""
    persisted: bool = False
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "service_id": self.service_id,
            "plugin_id": self.plugin_id,
            "previous_provider": self.previous_provider,
            "persisted": self.persisted,
            "details": dict(self.details),
        }


class ProviderConfigStore:
    """核心提供者覆盖表的持久化存储（schema v1）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.last_error = ""

    def load_core_providers(self) -> Dict[str, str]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            self.last_error = f"无法读取核心提供者配置：{exc}"
            return {}
        if not isinstance(payload, Mapping):
            self.last_error = "核心提供者配置文件顶层必须是对象。"
            return {}
        raw = payload.get("core_providers")
        if not isinstance(raw, Mapping):
            return {}
        result: Dict[str, str] = {}
        for key, value in raw.items():
            if isinstance(key, str) and isinstance(value, str) and key.strip() and value.strip():
                result[key.strip()] = value.strip()
        return result

    def save_core_providers(self, overrides: Mapping[str, str]) -> bool:
        payload = {"version": 1, "core_providers": {str(k): str(v) for k, v in overrides.items()}}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
        except OSError as exc:
            self.last_error = f"无法保存核心提供者配置：{exc}"
            try:
                temporary.unlink(missing_ok=True)
            except (OSError, UnboundLocalError):
                pass
            return False
        self.last_error = ""
        return True


def list_core_provider_candidates(
    manifests: Iterable[PluginManifestV2],
    service_id: str,
) -> Tuple[str, ...]:
    """列出声明为某核心服务提供者且契约版本兼容的已发现插件 ID。"""
    ids = []
    for manifest in manifests:
        for decl in manifest.provides_services:
            if (
                decl.service_id == service_id
                and decl.role is ServiceRole.CORE_PROVIDER
                and compat_module.version_declaration_accepts(decl.version, "2.0")
            ):
                ids.append(manifest.id)
                break
    return tuple(sorted(set(ids)))


class CoreProviderPolicy:
    """核心提供者默认值与用户覆盖表的唯一管理者。"""

    def __init__(
        self,
        defaults: Mapping[str, str],
        *,
        config_store: Optional[ProviderConfigStore] = None,
        config_path: Optional[str | Path] = None,
        quarantine_check: Optional[Callable[[str, str], bool]] = None,
    ) -> None:
        self._defaults: Dict[str, str] = {str(k): str(v) for k, v in defaults.items()}
        if config_store is not None:
            self._store = config_store
        elif config_path is not None:
            self._store = ProviderConfigStore(config_path)
        else:
            self._store = None
        self._quarantine_check = quarantine_check
        self._overrides: Dict[str, str] = {}
        if self._store is not None:
            loaded = self._store.load_core_providers()
            for service_id, plugin_id in loaded.items():
                if service_id in self._defaults and plugin_id != self._defaults[service_id]:
                    self._overrides[service_id] = plugin_id

    @property
    def defaults(self) -> Mapping[str, str]:
        return dict(self._defaults)

    @property
    def overrides(self) -> Mapping[str, str]:
        return dict(self._overrides)

    @property
    def last_error(self) -> str:
        return self._store.last_error if self._store is not None else ""

    def set_quarantine_check(self, check: Optional[Callable[[str, str], bool]]) -> None:
        self._quarantine_check = check

    def default_provider(self, service_id: str) -> str:
        return self._defaults.get(str(service_id), "")

    def effective_provider(self, service_id: str) -> str:
        sid = str(service_id)
        return self._overrides.get(sid) or self._defaults.get(sid, "")

    def effective_providers(self) -> Dict[str, str]:
        return {service_id: self.effective_provider(service_id) for service_id in self._defaults}

    def override_of(self, service_id: str) -> Optional[str]:
        return self._overrides.get(str(service_id))

    def is_non_default(self, service_id: str) -> bool:
        return self.effective_provider(service_id) != self.default_provider(service_id)

    def _persist(self) -> bool:
        if self._store is None:
            return True
        return self._store.save_core_providers(self._overrides)

    def switch_provider(
        self,
        service_id: str,
        plugin_id: str,
        *,
        ui_confirmed: bool = False,
        actor: str = "agent",
        candidates: Optional[Iterable[str]] = None,
    ) -> ProviderSwitchReceipt:
        """设置页显式切换核心提供者（唯一允许的修改路径）。"""
        sid = str(service_id or "").strip()
        pid = str(plugin_id or "").strip()
        if sid not in self._defaults:
            return ProviderSwitchReceipt(False, ErrorCode.INVALID_PARAMS.value, f"未知的核心服务：{service_id}", sid, pid)
        if not pid:
            return ProviderSwitchReceipt(False, ErrorCode.INVALID_PARAMS.value, "插件 ID 不能为空。", sid, pid)
        if not policy_module.can_actor_modify_core_providers(actor):
            return ProviderSwitchReceipt(
                False,
                ErrorCode.NOT_AUTHORIZED.value,
                "插件与 Agent 不得修改核心服务提供者；只能由用户在设置页显式确认切换。",
                sid,
                pid,
                previous_provider=self.effective_provider(sid),
            )
        decision = authorization_decision(AuthorizationClass.REPLACE_CORE_PROVIDER, AuthorizationLevel.ASK)
        if decision is not AuthorizationDecision.REQUIRE_UI_CONFIRM or not ui_confirmed:
            return ProviderSwitchReceipt(
                False,
                ErrorCode.CONFIRMATION_REQUIRED.value,
                "切换核心服务提供者必须由用户在设置页界面上显式确认。",
                sid,
                pid,
                previous_provider=self.effective_provider(sid),
            )
        if candidates is not None:
            allowed = {str(item) for item in candidates}
            if pid not in allowed:
                return ProviderSwitchReceipt(
                    False,
                    ErrorCode.PROVIDER_CONFLICT.value,
                    f"插件 {pid} 未声明为 {sid} 的核心提供者或契约版本不满足。",
                    sid,
                    pid,
                    previous_provider=self.effective_provider(sid),
                )
        if self._quarantine_check is not None and self._quarantine_check(sid, pid):
            return ProviderSwitchReceipt(
                False,
                ErrorCode.PROVIDER_QUARANTINED.value,
                f"插件 {pid} 处于崩溃隔离状态，请先重置或重新启用。",
                sid,
                pid,
                previous_provider=self.effective_provider(sid),
            )
        previous = self.effective_provider(sid)
        if pid == previous:
            return ProviderSwitchReceipt(True, ErrorCode.OK.value, "已经是当前核心提供者。", sid, pid, previous, False)
        if pid == self._defaults.get(sid):
            self._overrides.pop(sid, None)
        else:
            self._overrides[sid] = pid
        persisted = self._persist()
        if not persisted:
            if previous == self._defaults.get(sid):
                self._overrides.pop(sid, None)
            else:
                self._overrides[sid] = previous
            return ProviderSwitchReceipt(
                False,
                ErrorCode.INVALID_PARAMS.value,
                self.last_error or "无法保存核心提供者配置。",
                sid,
                pid,
                previous,
                False,
            )
        return ProviderSwitchReceipt(
            True,
            ErrorCode.OK.value,
            f"已将 {sid} 的提供者切换为 {pid}（下次启动或重新激活生效）。",
            sid,
            pid,
            previous,
            True,
        )

    def reset_to_default(
        self,
        service_id: str,
        *,
        ui_confirmed: bool = False,
        actor: str = policy_module.SETTINGS_UI_ACTOR,
    ) -> ProviderSwitchReceipt:
        sid = str(service_id or "").strip()
        default = self.default_provider(sid)
        if not default:
            return ProviderSwitchReceipt(False, ErrorCode.INVALID_PARAMS.value, f"未知的核心服务：{service_id}", sid)
        return self.switch_provider(
            sid, default, ui_confirmed=ui_confirmed, actor=actor, candidates=[default]
        )

    def reset_after_failure(self, service_id: str, plugin_id: Optional[str] = None) -> str:
        """内核崩溃/致命错误回退专用：清除覆盖并回落到随附默认提供者。

        插件与 Agent 不能通过宿主公开接口调用本方法；它只在提供者隔离与启动回退
        路径上由内核生命周期调用。
        """
        sid = str(service_id or "").strip()
        previous = self.effective_provider(sid)
        if sid not in self._defaults:
            return previous
        if plugin_id is not None and self._overrides.get(sid) != str(plugin_id):
            # 当前有效提供者与故障提供者不同：保留其他提供者的覆盖不变。
            return previous
        if sid in self._overrides:
            self._overrides.pop(sid, None)
            self._persist()
        return previous

    def reset_all_after_failure(self) -> None:
        if self._overrides:
            self._overrides.clear()
            self._persist()
