"""对实际登记的贡献逐项应用制作者范围及本机限制。"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

from bandscope.contracts.agent import ACTION_SCOPES, AgentToolContribution
from bandscope.contracts.errors import NotAuthorizedError, StalePluginInstanceError
from bandscope.contracts.plugin import PluginOrigin
from bandscope.contracts.services import CORE_AGENT, CORE_SHELL, EXT_AGENT_TOOLS, EXT_CANVAS_TOOLS
from bandscope.kernel.caller import current_caller_plugin_id

SERVICE_ID = "kernel.action_access"


@dataclass(frozen=True)
class _Origin:
    channel: str
    caller_id: str
    session_id: str
    valid: Optional[Callable[[], bool]]
    # 查询失败状态只需核对原会话和来源。写入还要核对原动作与所有参与算法。
    request: Optional["_Origin"] = None

    def live(self) -> bool:
        try:
            return self.valid is None or bool(self.valid())
        except Exception:
            return False


def _minimum(*scopes):
    return min(scopes, key=ACTION_SCOPES.index)


class ActionAccess:
    """只信任当前实例的注册记录，动作名和命令名不表示用户授权。"""

    def __init__(self, runtime):
        self._runtime = runtime
        self._key = os.urandom(32)
        self._origin = ContextVar("bandscope_action_origin", default=None)
        self._path = runtime.state_dir / "action-access.json"
        self._lock = threading.RLock()
        self._revision = 0
        self._revoked = {}
        self._limits = {}
        # 制作者在重新验证前立即收紧当前试用副本。失败回退会重建同一路径。
        # 插件管理器中的用户限制独立持久化，试用和改版均不能放宽它。
        self._trial_caps = {}
        self._legacy = {}
        self._unreadable = False
        if self._path.is_file():
            try:
                saved = json.loads(self._path.read_text(encoding="utf-8"))
                for field in ("limits", "legacy"):
                    if not isinstance(saved[field], dict) or any(
                        not isinstance(row, dict) or any(s not in ACTION_SCOPES for s in row.values())
                        for row in saved[field].values()
                    ):
                        raise ValueError(field)
                self._limits, self._legacy = saved["limits"], saved["legacy"]
            except (KeyError, TypeError, ValueError, OSError):
                # 损坏的权限记录不能解释为用户从未撤权。
                self._unreadable = True

    def _save(self):
        if self._unreadable:
            raise NotAuthorizedError("无法读回本机调用限制，请先修复权限记录。")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f".{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps({"limits": self._limits, "legacy": self._legacy},
                                      ensure_ascii=False, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self._path)
        finally:
            tmp.unlink(missing_ok=True)

    def authorize(self, caller, name, args, kwargs):
        agent = self._runtime.services.owner_of(CORE_AGENT)
        shell = self._runtime.services.owner_of(CORE_SHELL)
        if name in ("channel", "origin_key", "allows_extension", "ticket"):
            return True
        if self._runtime.active_instance(caller.plugin_id) is not caller:
            return False
        if name in ("invocation", "allows", "revision", "bind"):
            if caller.plugin_id == agent:
                return True
        if name == "allows_command" and caller.plugin_id == shell:
            return True
        if name in ("restrict", "describe") and caller.plugin_id in (shell, agent):
            if self._origin.get() is None:
                return True
        raise NotAuthorizedError("当前调用方无权管理或更换助手调用范围。")

    def channel(self):
        origin = self._origin.get()
        return origin.channel if origin else "manual"

    def ticket(self) -> Callable[[], bool]:
        """查询旧任务前核对原会话、来源和连接。写入前还必须复查实际贡献句柄。"""
        origin = self._origin.get()
        return (origin.request or origin).live if origin else lambda: True

    def revision(self) -> int:
        """仅用于拒绝向旧授权返回缓存回执，不能据此重新派发操作。"""
        with self._lock:
            return self._revision

    def _invalidate(self, plugin_id=None, key=None, scope=None):
        with self._lock:
            self._revision += 1
            if scope is not None:
                for channel in ACTION_SCOPES[ACTION_SCOPES.index(scope) + 1:]:
                    self._revoked[plugin_id, key, channel] = self._revision

    @contextmanager
    def bind(self, item):
        """保留实际入口的实例与权限，算法提交前仍须同时满足两者。"""
        origin = self._origin.get()
        if origin is None or not self.allows(item, origin.channel):
            raise NotAuthorizedError("助手动作不可用或授权已失效。")
        record = next((r for r in self._runtime.extensions.records(EXT_AGENT_TOOLS) if r.item is item), None)
        if record is None:
            raise NotAuthorizedError("该助手动作已停止提供。")
        pid, token = record.owner_plugin_id, record.owner_token
        stamp_key = pid, item.tool_id, origin.channel
        stamp = self._revoked.get(stamp_key)

        def valid():
            if self._revoked.get(stamp_key) != stamp or not origin.live():
                return False
            instance = self._runtime.active_instance(pid)
            if not instance or instance.instance_token != token:
                return False
            return (any(row is record for row in self._runtime.extensions.records(EXT_AGENT_TOOLS))
                    and _minimum(origin.channel, self._effective(instance, item.tool_id, tool=True)["scope"])
                    == origin.channel)

        context_token = self._origin.set(replace(origin, valid=valid, request=origin.request or origin))
        try:
            if not valid():
                raise NotAuthorizedError("助手动作已失效。")
            yield
        finally:
            self._origin.reset(context_token)

    def origin_key(self) -> str:
        """为跨调用候选绑定发起方，不向扩展暴露会话或连接标识。"""
        origin = self._origin.get()
        if origin is None:
            return "manual"
        if not origin.live():
            raise NotAuthorizedError("调用授权已失效。")
        payload = json.dumps([origin.channel, origin.caller_id, origin.session_id]).encode()
        return hashlib.blake2s(payload, key=self._key).hexdigest()

    @contextmanager
    def invocation(self, channel, *, caller_id="", session_id="", valid=None):
        if channel not in ("internal", "external"):
            raise NotAuthorizedError("未知助手入口。")
        # 内部转发不得覆盖原始连接的来源与撤销检查。
        origin = self._origin.get() or _Origin(channel, caller_id, session_id, valid)
        if not origin.live():
            raise NotAuthorizedError("本次调用的授权已失效。")
        token = self._origin.set(origin)
        try:
            yield
        finally:
            self._origin.reset(token)

    def _records(self, plugin_id):
        instance = self._runtime.active_instance(plugin_id)
        if instance:
            for point in (EXT_AGENT_TOOLS, EXT_CANVAS_TOOLS):
                for record in self._runtime.extensions.records(point):
                    if record.owner_token == instance.instance_token:
                        yield record

    def _guard_handler(self, item, instance):
        """插件可能在手动使用时保存处理函数，再从助手动作中转调。每次调用重新核对。"""
        if not isinstance(item, AgentToolContribution) or item.handler is None:
            return item
        handler = item.handler

        def invoke(*args, **kwargs):
            if not instance.active or not any(
                record.item is protected and record.owner_token == instance.instance_token
                for record in self._runtime.extensions.records(EXT_AGENT_TOOLS)
            ):
                raise StalePluginInstanceError("动作已停用，请重新查询。")
            if self._origin.get() is None:
                return handler(*args, **kwargs)
            with self.bind(protected):
                return handler(*args, **kwargs)

        protected = replace(item, handler=invoke)
        return protected

    def remember(self, instance):
        """首次加载旧清单后固定实际动作集。后续未声明范围的新 ID 不继承。"""
        manifest = instance.manifest
        if manifest is None or instance.origin is PluginOrigin.BUNDLED or self._unreadable:
            return
        pid = instance.plugin_id
        with self._lock:
            if pid in self._legacy:
                # 进入带范围声明的版本后，旧格式不能把已经收回的范围重新打开。
                if not manifest.action_access_version or instance.is_trial or not self._legacy[pid]:
                    return
            actions = {}
            if not manifest.action_access_version and not instance.is_trial:
                for record in self._records(pid):
                    key = getattr(record.item, "tool_id", "")
                    if record.extension_point == EXT_AGENT_TOOLS and key in manifest.contributes.agent_tools:
                        actions[key] = "external"
            self._legacy[pid] = actions
            try:
                self._save()
            except OSError:
                self._legacy[pid] = {}

    def _declared(self, instance, key, *, tool=False):
        manifest = instance.manifest
        if manifest is not None and manifest.action_access_version:
            return manifest.action_access.get(key, "manual"), False
        if not tool:
            return ("external" if instance.origin is PluginOrigin.BUNDLED else "manual"), False
        if manifest is None:
            # 内核直接注入的 2.x 对象没有可迁移的磁盘清单。
            return ("manual" if instance.is_trial else "external"), True
        if instance.is_trial:
            return "manual", False
        if key not in manifest.contributes.agent_tools:
            return "manual", False
        if instance.origin is PluginOrigin.BUNDLED:
            return "external", False
        actions = self._legacy.get(instance.plugin_id, {})
        return actions.get(key, "manual"), key in actions

    def _effective(self, instance, key, *, tool=False):
        declared, legacy = self._declared(instance, key, tool=tool)
        with self._lock:
            cap = self._limits.get(instance.plugin_id, {}).get(key, "external")
            trial = self._trial_caps.get((instance.plugin_id, instance.directory, key), "external")
            scope = "manual" if self._unreadable else _minimum(declared, cap, trial)
        return {"scope": scope, "declared": declared, "legacy": legacy}

    def _prepare_restore(self, plugin_id, previous, target, manifest):
        """撤回代码不能撤回用户收窄的授权。新目录须在激活前继承更窄的范围。"""
        rows = self.describe(plugin_id)
        keys = set(manifest.contributes.agent_tools) | set(manifest.contributes.canvas_tools)
        keys.update(item.id for item in manifest.extensions.contributes)
        with self._lock:
            for key in keys:
                old = self._trial_caps.get((plugin_id, previous, key), "external")
                current = rows.get(key, {}).get("scope", "manual")
                self._trial_caps[plugin_id, target, key] = _minimum(old, current)

    def _forget_trial(self, path):
        with self._lock:
            for key in tuple(self._trial_caps):
                if key[1] == path:
                    del self._trial_caps[key]

    def describe(self, plugin_id):
        instance = self._runtime.active_instance(plugin_id)
        if not instance:
            return {}
        rows = {}
        for record in self._records(plugin_id):
            key = getattr(record.item, "tool_id", "")
            if key:
                rows[key] = dict(self._effective(instance, key, tool=record.extension_point == EXT_AGENT_TOOLS),
                                 title=getattr(record.item, "title", "") or key)
        for desc in self._runtime.extensions_catalog.list_contributions(available_only=False):
            if desc.owner_plugin_id == plugin_id:
                key = desc.contribution_id
                rows.setdefault(key, dict(self._effective(instance, key), title=desc.display_name or key))
        return rows

    def restrict(self, plugin_id, action_id, scope):
        with self._lock:
            row = self.describe(plugin_id).get(action_id)
            if not row or scope not in ACTION_SCOPES or _minimum(scope, row["declared"]) != scope:
                raise NotAuthorizedError("不能超出制作者允许的范围。")
            caller = current_caller_plugin_id()
            if caller and caller == self._runtime.services.owner_of(CORE_AGENT):
                instance = self._runtime.active_instance(plugin_id)
                if not instance or not instance.is_trial or _minimum(scope, row["scope"]) != scope:
                    raise NotAuthorizedError("制作者只能在试用期间收紧当前副本的范围。")
                self._trial_caps[plugin_id, instance.directory, action_id] = scope
                self._invalidate(plugin_id, action_id, scope)
                return self.describe(plugin_id)
            old = self._limits.get(plugin_id, {})
            self._limits[plugin_id] = {**old, action_id: scope}
            try:
                self._save()
            except Exception:
                self._limits[plugin_id] = old
                raise
            self._invalidate(plugin_id, action_id, scope)
            return self.describe(plugin_id)

    def allows(self, item, channel):
        origin = self._origin.get()
        if origin and not origin.live():
            return False
        if channel not in ("internal", "external"):
            return False
        if origin and origin.channel == "external":
            channel = "external"
        for point in (EXT_AGENT_TOOLS, EXT_CANVAS_TOOLS):
            for record in self._runtime.extensions.records(point):
                if record.item is not item:
                    continue
                owner = self._runtime.active_instance(record.owner_plugin_id)
                if not owner or owner.instance_token != record.owner_token:
                    return False
                scope = self._effective(owner, item.tool_id, tool=point == EXT_AGENT_TOOLS)["scope"]
                return _minimum(channel, scope) == channel
        return False

    def allows_command(self, owner_plugin_id, command_id):
        origin = self._origin.get()
        if origin is None:
            return True
        if not origin.live():
            return False
        instance = self._runtime.active_instance(owner_plugin_id)
        if instance is None:
            return False
        bound = [rec.item for rec in self._records(owner_plugin_id)
                 if rec.extension_point == EXT_AGENT_TOOLS and rec.item.command_id == command_id]
        if bound:
            return all(self.allows(item, origin.channel) for item in bound)
        # 仅保留随附宿主执行已有业务所需的内部命令。
        return instance.origin is PluginOrigin.BUNDLED

    def allows_extension(self, owner_plugin_id, contribution_id):
        return self._check_extension(owner_plugin_id, contribution_id, self._origin.get())

    def _check_extension(self, plugin_id, key, origin):
        if origin is None:
            return True
        instance = self._runtime.active_instance(plugin_id)
        if not instance or not origin.live():
            return False
        return _minimum(origin.channel, self._effective(instance, key)["scope"]) == origin.channel

    def capture(self, plugin_id, key):
        """后台调用仍须重查发起时的授权，手动取得的句柄也要检查当前调用者。"""
        origin = self._origin.get()
        stamp_key = (plugin_id, key, origin.channel) if origin else None
        stamp = self._revoked.get(stamp_key)

        def check():
            return (self._revoked.get(stamp_key) == stamp and self._check_extension(plugin_id, key, origin)
                    and self.allows_extension(plugin_id, key))

        return check
