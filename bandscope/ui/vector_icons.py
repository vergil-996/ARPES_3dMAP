# -*- coding: utf-8 -*-
"""Crisp SVG vector icons shared by calibration, workspace card, and axis dialog.

Zero plugin imports and zero import-time side effects: icons are constructed on
demand via ``FluentIconEngine`` so they stay sharp at 100%, 125%, 150%, and 200%
display scaling.
"""
from __future__ import annotations

from PyQt5.QtCore import QSize
from PyQt5.QtGui import QIcon

from bandscope.ui import theme
from bandscope.ui.fluent_icon import FluentIconEngine


def svg_icon(svg: str) -> QIcon:
    """Build a scalable QIcon from inline SVG markup."""
    return QIcon(FluentIconEngine(svg.encode("utf-8")))


def _color(value: str | None = None, *, fallback: str | None = None) -> str:
    return str(value or fallback or theme.TEXT_1)


def slanted_ruler_icon(color: str | None = None) -> QIcon:
    """Slanted ruler icon representing slice calibration."""
    c = _color(color)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <rect x="2.8" y="8.6" width="18.4" height="6.8" rx="1.6" transform="rotate(-45 12 12)"/>
      <line x1="7.8" y1="12.2" x2="9.7" y2="14.1"/>
      <line x1="10.4" y1="9.6" x2="11.7" y2="10.9"/>
      <line x1="12.6" y1="7.4" x2="14.5" y2="9.3"/>
      <line x1="15.2" y1="4.8" x2="16.5" y2="6.1"/>
    </svg>'''
    return svg_icon(svg)


def check_icon(color: str | None = None) -> QIcon:
    """Checkmark icon for confirm actions."""
    c = _color(color)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M5 12.5l4.6 4.6L19 7.7"/>
    </svg>'''
    return svg_icon(svg)


def reset_arc_icon(color: str | None = None) -> QIcon:
    """Counter-clockwise arc arrow icon for reset actions."""
    c = _color(color)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
      <path d="M4.5 9.5A8 8 0 1 1 5.8 16"/>
      <polyline points="4.5 4.8 4.5 9.5 9.2 9.5"/>
    </svg>'''
    return svg_icon(svg)


def cancel_icon(color: str | None = None) -> QIcon:
    """Cross icon for cancel actions."""
    c = _color(color)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="2.0" stroke-linecap="round" stroke-linejoin="round">
      <line x1="6.5" y1="6.5" x2="17.5" y2="17.5"/>
      <line x1="17.5" y1="6.5" x2="6.5" y2="17.5"/>
    </svg>'''
    return svg_icon(svg)


def axis_toggle_icon(axis: str, *, color: str | None = None, accent: str | None = None) -> QIcon:
    """Right-angle axes icon with a blue ticked double arrow showing active calibration axis."""
    c = _color(color, fallback=theme.TEXT_2)
    a = str(accent or "#3B82F6")
    if axis == "h":
        arrow = f'''
          <line x1="7.5" y1="15.2" x2="19.8" y2="15.2" stroke="{a}" stroke-width="2.0"/>
          <polyline points="10.2 12.9 7.5 15.2 10.2 17.5" stroke="{a}" stroke-width="1.9"/>
          <polyline points="17.1 12.9 19.8 15.2 17.1 17.5" stroke="{a}" stroke-width="1.9"/>
          <line x1="11.6" y1="13.5" x2="11.6" y2="16.9" stroke="{a}" stroke-width="1.4"/>
          <line x1="13.8" y1="13.9" x2="13.8" y2="16.5" stroke="{a}" stroke-width="1.4"/>
          <line x1="16.0" y1="13.5" x2="16.0" y2="16.9" stroke="{a}" stroke-width="1.4"/>'''
    else:
        arrow = f'''
          <line x1="9.2" y1="4.2" x2="9.2" y2="16.5" stroke="{a}" stroke-width="2.0"/>
          <polyline points="6.9 6.9 9.2 4.2 11.5 6.9" stroke="{a}" stroke-width="1.9"/>
          <polyline points="6.9 13.8 9.2 16.5 11.5 13.8" stroke="{a}" stroke-width="1.9"/>
          <line x1="7.5" y1="8.3" x2="10.9" y2="8.3" stroke="{a}" stroke-width="1.4"/>
          <line x1="7.9" y1="10.5" x2="10.5" y2="10.5" stroke="{a}" stroke-width="1.4"/>
          <line x1="7.5" y1="12.7" x2="10.9" y2="12.7" stroke="{a}" stroke-width="1.4"/>'''
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke-linecap="round" stroke-linejoin="round">
      <polyline points="4.5 3.5 4.5 19.5 20.5 19.5" stroke="{c}" stroke-width="1.7"/>
      {arrow}
    </svg>'''
    return svg_icon(svg)


def grip_dots_icon(color: str | None = None) -> QIcon:
    """Six-dot grip handle icon for draggable popups."""
    c = _color(color, fallback=theme.TEXT_3)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="{c}">
      <circle cx="5.2" cy="3.5" r="1.25"/>
      <circle cx="10.8" cy="3.5" r="1.25"/>
      <circle cx="5.2" cy="8.0" r="1.25"/>
      <circle cx="10.8" cy="8.0" r="1.25"/>
      <circle cx="5.2" cy="12.5" r="1.25"/>
      <circle cx="10.8" cy="12.5" r="1.25"/>
    </svg>'''
    return svg_icon(svg)


def cube_export_icon(color: str | None = None) -> QIcon:
    """Data cube with outward arrow icon for exporting calibrated volume."""
    c = _color(color, fallback=theme.TEXT_2)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
      <path d="M12 3.2l7.5 4.1v4.4"/>
      <path d="M12 3.2L4.5 7.3v9.4L12 20.8l3.6-2"/>
      <path d="M4.5 7.3L12 11.4l7.5-4.1"/>
      <line x1="12" y1="11.4" x2="12" y2="20.8"/>
      <line x1="14.5" y1="16.2" x2="21.0" y2="16.2"/>
      <polyline points="18.3 13.5 21.0 16.2 18.3 18.9"/>
    </svg>'''
    return svg_icon(svg)


def double_cube_plus_icon(color: str | None = None) -> QIcon:
    """Double data cube with plus icon for 'open as new source'."""
    c = _color(color)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round">
      <path d="M9.5 3.5l5.5 3v6.2l-5.5 3L4 12.7V6.5l5.5-3z"/>
      <path d="M4 6.5l5.5 3 5.5-3"/>
      <line x1="9.5" y1="9.5" x2="9.5" y2="15.7"/>
      <path d="M15 9.2l4.8 2.6v4.6"/>
      <path d="M11.6 18.2l3.2 1.8"/>
      <line x1="18.5" y1="16.5" x2="18.5" y2="21.5"/>
      <line x1="16.0" y1="19.0" x2="21.0" y2="19.0"/>
    </svg>'''
    return svg_icon(svg)


def drawing_ratio_icon(color: str | None = None) -> QIcon:
    """Aspect-ratio box icon for drawing ratio settings."""
    c = _color(color)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      <rect x="3.5" y="5.5" width="17" height="13" rx="2"/>
      <polyline points="7.5 11.5 7.5 8.5 10.5 8.5"/>
      <polyline points="16.5 12.5 16.5 15.5 13.5 15.5"/>
    </svg>'''
    return svg_icon(svg)


def display_smoothing_icon(color: str | None = None) -> QIcon:
    """Soft-edge pixel/drop smoothing icon for the tri-state display smoothing tool."""
    c = _color(color)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{c}" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
      <path d="M12 3.2C8.4 7.7 5.6 11.1 5.6 14.3a6.4 6.4 0 0 0 12.8 0c0-3.2-2.8-6.6-6.4-11.1z"/>
      <path d="M8.9 14.6a3.3 3.3 0 0 0 3.2 3.1" opacity="0.85"/>
    </svg>'''
    return svg_icon(svg)


def icon_size(px: int = 18) -> QSize:
    return QSize(int(px), int(px))


def vector_icon(name: str, *, color: str | None = None, accent: str | None = None) -> QIcon:
    """Resolve a vector icon by logical name using the given theme color."""
    key = str(name or "").strip()
    if key == "slanted_ruler":
        return slanted_ruler_icon(color)
    if key == "check":
        return check_icon(color)
    if key == "reset_arc":
        return reset_arc_icon(color)
    if key == "cancel":
        return cancel_icon(color)
    if key == "axis_toggle_h":
        return axis_toggle_icon("h", color=color, accent=accent)
    if key == "axis_toggle_v":
        return axis_toggle_icon("v", color=color, accent=accent)
    if key == "grip_dots":
        return grip_dots_icon(color)
    if key == "cube_export":
        return cube_export_icon(color)
    if key == "double_cube_plus":
        return double_cube_plus_icon(color)
    if key == "drawing_ratio":
        return drawing_ratio_icon(color)
    if key == "display_smoothing":
        return display_smoothing_icon(color)
    raise ValueError(f"Unknown vector icon: {key!r}")


def set_button_vector_icon(
    button,
    name: str,
    size: int = 16,
    *,
    color_role: str = "TEXT_2",
    on_accent: bool = False,
) -> None:
    """Attach a theme-reactive vector icon to a Qt button.

    Sets ``vectorIconName`` / ``vectorIconSize`` / ``vectorIconColorRole`` /
    ``vectorIconOnAccent`` so ``bandscope.ui.theme`` automatically recolors the
    icon whenever the palette switches between dark and light themes.
    """
    key = str(name or "").strip()
    role = str(color_role or "TEXT_2")
    button.setProperty("vectorIconName", key)
    button.setProperty("vectorIconSize", int(size))
    button.setProperty("vectorIconColorRole", role)
    button.setProperty("vectorIconOnAccent", bool(on_accent))
    button.setIconSize(QSize(int(size), int(size)))
    palette = theme.PALETTES.get(theme.current_theme(), {})
    color = theme.ACCENT_ON if on_accent else palette.get(role, theme.TEXT_2)
    button.setIcon(vector_icon(key, color=color))


__all__ = [
    "axis_toggle_icon",
    "cancel_icon",
    "check_icon",
    "cube_export_icon",
    "display_smoothing_icon",
    "double_cube_plus_icon",
    "drawing_ratio_icon",
    "grip_dots_icon",
    "icon_size",
    "reset_arc_icon",
    "set_button_vector_icon",
    "slanted_ruler_icon",
    "svg_icon",
    "vector_icon",
]
