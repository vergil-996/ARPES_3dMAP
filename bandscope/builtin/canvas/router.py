# -*- coding: utf-8 -*-
"""2D/3D 原图输入路由与相机仲裁状态机。

规则（与 contracts/canvas.py 一致）：
- 工具在 press 返回 `EventAction.CONSUME` 时锁定本次手势：在 release 或 cancel 之前，
  相机（VTK 轨道器 / 默认平移缩放）不得接管鼠标，所有 move/release 事件直达工具。
- 返回 `PASS_THROUGH` 时事件放行给画布默认相机手势。
- 激活新工具会抢占当前工具（`on_deactivate(reason="preempted")`），并触发一次
  `phase="cancel"` 指针事件释放指针捕获；工具抛错时自动按 `plugin_crashed` 清理，
  不让异常冒到 UI 线程。
"""
from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any, Callable, List, Optional, Tuple

from bandscope.contracts.canvas import (
    DEFAULT_EXCLUSIVITY_GROUP,
    EventAction,
    PointerEvent2D,
    PointerEvent3D,
    RaySegment3D,
)

_LOGGER = logging.getLogger("bandscope.canvas.router")


class InputRouter:
    """每视图一份的输入路由与相机锁状态机。"""

    def __init__(
        self,
        view_id: str,
        *,
        surface_kind: str = "2d",
        on_camera_lock_changed: Optional[Callable[[bool], None]] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.view_id = str(view_id)
        self.surface_kind = str(surface_kind)
        self._on_camera_lock_changed = on_camera_lock_changed
        self._logger = logger or _LOGGER
        self.page_id: str = ""
        self._tool: Any = None
        self.tool_id: str = ""
        self.exclusivity_group: str = ""
        self.provider: Any = None
        self.owner_plugin_id: str = ""
        self._locked = False
        self.last_event: Any = None
        self.last_action: EventAction = EventAction.PASS_THROUGH
        self.last_cancel_reason: str = ""
        self.cancel_dispatch_count = 0
        self.deactivate_count = 0
        #: 每次事件记录：(allowed/blocked, phase, button, tool_id)。
        self.camera_events: List[Tuple[str, str, str, str]] = []

    # ---- 状态查询 -----------------------------------------------------
    @property
    def active_tool(self) -> Any:
        return self._tool

    @property
    def camera_locked(self) -> bool:
        return self._locked

    @property
    def camera_allowed(self) -> bool:
        return not self._locked

    def set_page_id(self, page_id: str) -> None:
        self.page_id = str(page_id or "")

    # ---- 相机锁通知 ---------------------------------------------------
    def _set_camera_locked(self, locked: bool) -> None:
        locked = bool(locked)
        if locked == self._locked:
            return
        self._locked = locked
        callback = self._on_camera_lock_changed
        if callback is not None:
            try:
                callback(locked)
            except Exception:
                self._logger.exception("相机锁回调失败（view_id=%s）", self.view_id)

    def _record_camera(self, event: Any, blocked: bool) -> None:
        action = "blocked" if blocked else "allowed"
        phase = str(getattr(event, "phase", ""))
        button = str(getattr(event, "button", "none"))
        self.camera_events.append((action, phase, button, self.tool_id or ""))

    # ---- 工具生命周期 -------------------------------------------------
    def set_tool(self, tool: Any, *, provider: Any = None, owner_plugin_id: str = "") -> None:
        if tool is self._tool:
            if provider is not None:
                self.provider = provider
            if owner_plugin_id:
                self.owner_plugin_id = str(owner_plugin_id)
            return
        if self._tool is not None:
            self.deactivate("preempted")
        if tool is None:
            return
        tool_id = str(getattr(tool, "tool_id", "") or "")
        group = str(getattr(tool, "exclusivity_group", "") or DEFAULT_EXCLUSIVITY_GROUP)
        resolved_owner = str(owner_plugin_id or getattr(provider, "owner_plugin_id", "") or "")
        # 先写入活动工具引用再回调 on_activate，保证工具在激活回调内查询 active_tool 与按钮状态一致。
        self._tool = tool
        self.tool_id = tool_id
        self.exclusivity_group = group
        self.provider = provider
        self.owner_plugin_id = resolved_owner
        self._set_camera_locked(False)
        try:
            tool.on_activate(self.view_id)
        except Exception:
            self._tool = None
            self.tool_id = ""
            self.exclusivity_group = ""
            self.provider = None
            self.owner_plugin_id = ""
            self._logger.exception("工具激活失败（tool_id=%s）", tool_id)
            return

    def deactivate(
        self,
        reason: str = "preempted",
        *,
        notify_cancel: bool = True,
        notify_deactivate: bool = True,
    ) -> None:
        """强制取消活动工具并归还输入权；幂等。"""
        tool = self._tool
        self.deactivate_count += 1
        self._set_camera_locked(False)
        if tool is None:
            return
        # 先摘掉活动工具引用，回调重入时不会再次取消同一工具。
        self._tool = None
        previous_last = self.last_event
        self.last_cancel_reason = str(reason)
        if notify_cancel:
            cancel_event = self._build_cancel_event(previous_last)
            self.cancel_dispatch_count += 1
            self._record_camera(cancel_event, blocked=False)
            try:
                tool.on_pointer_event(cancel_event)
            except Exception:
                self._logger.exception(
                    "工具处理 cancel 事件抛错（tool_id=%s, reason=%s）", self.tool_id, reason
                )
        if notify_deactivate:
            try:
                tool.on_deactivate(self.view_id, str(reason))
            except Exception:
                self._logger.exception(
                    "工具 on_deactivate 抛错（tool_id=%s, reason=%s）", self.tool_id, reason
                )
        self.tool_id = ""
        self.exclusivity_group = ""
        self.provider = None
        self.owner_plugin_id = ""

    def _build_cancel_event(self, last_event: Any) -> Any:
        if isinstance(last_event, (PointerEvent2D, PointerEvent3D)):
            return replace(last_event, phase="cancel", button="none", wheel_delta=0.0)
        page_id = self.page_id
        if self.surface_kind == "3d":
            return PointerEvent3D(
                view_id=self.view_id,
                page_id=page_id,
                phase="cancel",
                button="none",
                modifiers=frozenset(),
                viewport_xy=(0.0, 0.0),
                ray=RaySegment3D(
                    origin_world=(0.0, 0.0, 0.0),
                    direction_world=(0.0, 0.0, 1.0),
                ),
            )
        return PointerEvent2D(
            view_id=self.view_id,
            page_id=page_id,
            phase="cancel",
            button="none",
            modifiers=frozenset(),
            viewport_xy=(0.0, 0.0),
            data_xy=None,
            in_axes=False,
            pixel_tolerance_data=(0.0, 0.0),
        )

    # ---- 事件派发 -----------------------------------------------------
    def _call_tool(self, tool: Any, event: Any) -> EventAction:
        try:
            action = tool.on_pointer_event(event)
        except Exception:
            self._logger.exception(
                "工具 on_pointer_event 抛错（tool_id=%s, phase=%s），自动清理",
                self.tool_id,
                getattr(event, "phase", ""),
            )
            self.deactivate("plugin_crashed", notify_cancel=False)
            return EventAction.PASS_THROUGH
        if isinstance(action, EventAction):
            return action
        try:
            return EventAction(action)
        except Exception:
            self._logger.warning(
                "工具返回了未知 EventAction（tool_id=%s）：%r，按 PASS_THROUGH 处理",
                self.tool_id,
                action,
            )
            return EventAction.PASS_THROUGH

    def dispatch(self, event: Any) -> EventAction:
        if event is None:
            return EventAction.PASS_THROUGH
        phase = str(getattr(event, "phase", ""))
        view_id = getattr(event, "view_id", None)
        if view_id:
            self.view_id = str(view_id)
        page_id = getattr(event, "page_id", None)
        if page_id:
            self.page_id = str(page_id)
        self.last_event = event

        if phase == "cancel":
            action = EventAction.PASS_THROUGH
            tool = self._tool
            if tool is not None:
                action = self._call_tool(tool, event)
            self.cancel_dispatch_count += 1
            self._set_camera_locked(False)
            self._record_camera(event, blocked=False)
            self.last_action = action
            return action

        tool = self._tool
        if tool is None:
            self._set_camera_locked(False)
            self._record_camera(event, blocked=False)
            self.last_action = EventAction.PASS_THROUGH
            return self.last_action

        if self._locked:
            action = self._call_tool(tool, event)
            self._record_camera(event, blocked=True)
            if phase == "release":
                self._set_camera_locked(False)
            self.last_action = action
            return action

        action = self._call_tool(tool, event)
        if action is EventAction.CONSUME:
            self._record_camera(event, blocked=True)
            if phase == "press":
                self._set_camera_locked(True)
        else:
            self._record_camera(event, blocked=False)
        self.last_action = action
        return action


__all__ = ["InputRouter"]
