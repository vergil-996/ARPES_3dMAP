# -*- coding: utf-8 -*-
"""Helper probe for frozen native-window acceptance.

Launched before the frozen executable. Locks onto the exact target process via
the unique --data-root marker (psutil cmdline match), waits for a stable main
window (title BandScope, >=500x350), records metadata, saves best-effort
screenshots, sends WM_CLOSE and waits for process exit. Always writes a JSON
report and always terminates the target on failure paths so the wrapper cannot
hang. Uses the venv Python (psutil available).
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import time
import traceback
from ctypes import wintypes
from pathlib import Path

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

HANDLE = wintypes.HANDLE
WM_CLOSE = 0x0010
GWL_STYLE = -16
GWL_EXSTYLE = -20
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

user32.EnumWindows.argtypes = [EnumWindowsProc, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.IsZoomed.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetWindowDC.argtypes = [wintypes.HWND]
user32.GetWindowDC.restype = HANDLE
user32.ReleaseDC.argtypes = [wintypes.HWND, HANDLE]
user32.ReleaseDC.restype = ctypes.c_int
user32.PrintWindow.argtypes = [wintypes.HWND, HANDLE, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
try:
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    user32.GetDpiForWindow.restype = wintypes.UINT
except Exception:
    pass

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = HANDLE
kernel32.CloseHandle.argtypes = [HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
kernel32.TerminateProcess.argtypes = [HANDLE, wintypes.UINT]
kernel32.TerminateProcess.restype = wintypes.BOOL

gdi32.CreateCompatibleDC.argtypes = [HANDLE]
gdi32.CreateCompatibleDC.restype = HANDLE
gdi32.CreateCompatibleBitmap.argtypes = [HANDLE, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = HANDLE
gdi32.SelectObject.argtypes = [HANDLE, HANDLE]
gdi32.SelectObject.restype = HANDLE
gdi32.DeleteObject.argtypes = [HANDLE]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.DeleteDC.argtypes = [HANDLE]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.BitBlt.argtypes = [HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         HANDLE, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.GetDIBits.argtypes = [HANDLE, HANDLE, wintypes.UINT, wintypes.UINT,
                            ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
gdi32.GetDIBits.restype = ctypes.c_int


def hwnd_int(value) -> int:
    return int(getattr(value, "value", value) or 0)


def describe_window(hwnd) -> dict:
    length = user32.GetWindowTextLengthW(hwnd)
    title_buf = ctypes.create_unicode_buffer(max(length + 2, 2))
    user32.GetWindowTextW(hwnd, title_buf, max(length + 2, 2))
    class_buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, class_buf, 256)
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    rect = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    info = {
        "hwnd": hwnd_int(hwnd),
        "pid": int(pid.value),
        "title": title_buf.value,
        "class_name": class_buf.value,
        "left": int(rect.left),
        "top": int(rect.top),
        "right": int(rect.right),
        "bottom": int(rect.bottom),
        "width": int(rect.right - rect.left),
        "height": int(rect.bottom - rect.top),
        "visible": bool(user32.IsWindowVisible(hwnd)),
        "zoomed": bool(user32.IsZoomed(hwnd)),
        "style": int(user32.GetWindowLongW(hwnd, GWL_STYLE)) & 0xFFFFFFFF,
        "exstyle": int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF,
    }
    try:
        info["dpi"] = int(user32.GetDpiForWindow(hwnd))
    except Exception:
        pass
    return info


def visible_windows_for_pid(pid: int) -> list:
    found = []

    def callback(hwnd, lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            info = describe_window(hwnd)
            if info["pid"] == int(pid) and info["width"] >= 20 and info["height"] >= 20:
                found.append(info)
        except Exception:
            pass
        return True

    proc = EnumWindowsProc(callback)
    user32.EnumWindows(proc, 0)
    found.sort(key=lambda w: w["width"] * w["height"], reverse=True)
    return found


def is_main_window(info: dict) -> bool:
    return (
        bool(info.get("visible"))
        and int(info.get("width", 0)) >= 500
        and int(info.get("height", 0)) >= 350
        and "bandscope" in str(info.get("title", "")).lower()
    )


def find_target_pid(exe_path: Path, marker: str):
    target = os.path.normcase(str(exe_path.resolve()))
    marker_low = marker.lower()
    try:
        import psutil
    except Exception:
        return None
    for proc in psutil.process_iter(["pid", "exe", "cmdline"]):
        try:
            exe = proc.info.get("exe") or ""
            if not exe or os.path.normcase(str(Path(exe).resolve())) != target:
                continue
            cmdline = " ".join(proc.info.get("cmdline") or [])
            if marker_low in cmdline.lower():
                return int(proc.info["pid"])
        except Exception:
            continue
    return None


def process_alive(handle) -> bool:
    if not handle:
        return False
    return kernel32.WaitForSingleObject(handle, 0) != WAIT_OBJECT_0


def get_exit_code(handle) -> int:
    code = wintypes.DWORD(0)
    if handle and kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
        return int(code.value)
    return -1


def capture_screen(rect: dict, out_path: Path) -> dict:
    from PIL import ImageGrab

    bbox = (int(rect["left"]), int(rect["top"]), int(rect["right"]), int(rect["bottom"]))
    image = ImageGrab.grab(bbox=bbox, all_screens=True)
    image.save(str(out_path))
    gray = image.convert("L")
    return {
        "path": str(out_path),
        "bytes": out_path.stat().st_size,
        "size": list(image.size),
        "luminance_extrema": list(gray.getextrema()),
    }


def capture_printwindow(hwnd: int, width: int, height: int, out_path: Path) -> dict:
    from PIL import Image

    hdc_window = user32.GetWindowDC(hwnd)
    if not hdc_window:
        raise RuntimeError("GetWindowDC failed")
    hdc_mem = gdi32.CreateCompatibleDC(hdc_window)
    if not hdc_mem:
        user32.ReleaseDC(hwnd, hdc_window)
        raise RuntimeError("CreateCompatibleDC failed")
    hbmp = gdi32.CreateCompatibleBitmap(hdc_window, width, height)
    old = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        printed = bool(user32.PrintWindow(hwnd, hdc_mem, 2))
        if not printed:
            gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_window, 0, 0, 0x00CC0020)

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", ctypes.c_long),
                ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        buffer = ctypes.create_string_buffer(width * height * 4)
        lines = gdi32.GetDIBits(
            hdc_mem, hbmp, 0, height, buffer, ctypes.cast(ctypes.byref(bmi), ctypes.c_void_p), 0
        )
        if lines == 0:
            raise RuntimeError("GetDIBits failed")
        image = Image.frombuffer(
            "RGBA", (width, height), buffer.raw, "raw", "BGRA", 0, 1
        ).convert("RGB")
        image.save(str(out_path))
        gray = image.convert("L")
        return {
            "path": str(out_path),
            "bytes": out_path.stat().st_size,
            "size": list(image.size),
            "print_window_ok": printed,
            "luminance_extrema": list(gray.getextrema()),
        }
    finally:
        gdi32.SelectObject(hdc_mem, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(hwnd, hdc_window)


def write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", required=True)
    parser.add_argument("--marker", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--ready-file", required=True)
    parser.add_argument("--window-timeout", type=float, default=120.0)
    parser.add_argument("--settle", type=float, default=6.0)
    parser.add_argument("--close-timeout", type=float, default=45.0)
    args = parser.parse_args()

    exe_path = Path(args.exe).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    report: dict = {
        "exe": str(exe_path),
        "marker": args.marker,
        "out_dir": str(out_dir),
        "window_found": False,
        "closed_cleanly": False,
        "killed": False,
        "screenshots": {},
        "transient_windows": [],
        "window_transitions": [],
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    handle = None
    target_pid = None
    try:
        Path(args.ready_file).write_text("ready", encoding="utf-8")
        overall_start = time.time()
        pid_deadline = overall_start + min(args.window_timeout, 60.0)
        while time.time() < pid_deadline:
            target_pid = find_target_pid(exe_path, args.marker)
            if target_pid is not None:
                break
            time.sleep(0.15)
        report["target_pid"] = target_pid
        if target_pid is None:
            report["error"] = "target_process_not_found"
            write_report(Path(args.report), report)
            return 0
        handle = kernel32.OpenProcess(
            PROCESS_TERMINATE | PROCESS_SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            int(target_pid),
        )
        report["process_handle_opened"] = bool(handle)
        report["pid_found_elapsed"] = round(time.time() - overall_start, 2)

        main_window = None
        transient_seen = {}
        deadline = time.time() + args.window_timeout
        while time.time() < deadline:
            if not process_alive(handle):
                report["error"] = "process_exited_before_window"
                report["exit_code_observed"] = get_exit_code(handle)
                write_report(Path(args.report), report)
                return 0
            windows = visible_windows_for_pid(target_pid)
            for win in windows:
                if is_main_window(win):
                    main_window = win
                    break
                transient_seen[win["hwnd"]] = {
                    "hwnd": win["hwnd"],
                    "title": win["title"],
                    "class_name": win["class_name"],
                    "width": win["width"],
                    "height": win["height"],
                    "zoomed": win["zoomed"],
                }
            if main_window is not None:
                break
            time.sleep(0.15)
        report["transient_windows"] = list(transient_seen.values())
        if main_window is None:
            report["error"] = "main_window_not_found"
            report["windows_at_timeout"] = visible_windows_for_pid(target_pid)
            kernel32.TerminateProcess(handle, 1)
            report["killed"] = True
            report["exit_code_observed"] = get_exit_code(handle)
            write_report(Path(args.report), report)
            return 0
        report["window_found"] = True
        report["window_found_elapsed"] = round(time.time() - overall_start, 2)
        report["window"] = main_window
        report["window_transitions"].append({"event": "shown", "t": report["window_found_elapsed"], "hwnd": main_window["hwnd"], "width": main_window["width"], "height": main_window["height"], "zoomed": main_window["zoomed"]})

        # Settle while tracking possible native handle changes.
        settle_deadline = time.time() + args.settle
        current_hwnd = main_window["hwnd"]
        while time.time() < settle_deadline:
            if not process_alive(handle):
                break
            windows = visible_windows_for_pid(target_pid)
            mains = [w for w in windows if is_main_window(w)]
            if mains:
                newest = mains[0]
                if newest["hwnd"] != current_hwnd:
                    report["window_transitions"].append({"event": "handle_changed", "t": round(time.time() - overall_start, 2), "hwnd": newest["hwnd"], "width": newest["width"], "height": newest["height"], "zoomed": newest["zoomed"]})
                    current_hwnd = newest["hwnd"]
                main_window = newest
            time.sleep(0.15)
        current_windows = visible_windows_for_pid(target_pid)
        mains = [w for w in current_windows if is_main_window(w)]
        if mains:
            main_window = mains[0]
            report["window"] = main_window
            report["window_after_settle"] = main_window
        else:
            report["window_after_settle"] = None
            report["window_still_valid"] = False

        if mains:
            report["window_still_valid"] = bool(user32.IsWindow(main_window["hwnd"]))
            try:
                screen_path = out_dir / "native_window_screen.png"
                report["screenshots"]["screen"] = capture_screen(main_window, screen_path)
            except Exception as exc:  # noqa: BLE001
                report["screenshots"]["screen_error"] = f"{type(exc).__name__}: {exc}"
            try:
                print_path = out_dir / "native_window_printwindow.png"
                report["screenshots"]["printwindow"] = capture_printwindow(
                    main_window["hwnd"],
                    max(int(main_window["width"]), 1),
                    max(int(main_window["height"]), 1),
                    print_path,
                )
            except Exception as exc:  # noqa: BLE001
                report["screenshots"]["printwindow_error"] = f"{type(exc).__name__}: {exc}"

            already_exited = not process_alive(handle)
            if already_exited:
                report["already_exited_before_close"] = True
                report["exit_code_observed"] = get_exit_code(handle)
                report["closed_cleanly"] = True
            else:
                posted = user32.PostMessageW(main_window["hwnd"], WM_CLOSE, 0, 0)
                report["wm_close_posted"] = bool(posted)
                close_started = time.time()
                wait = kernel32.WaitForSingleObject(handle, int(args.close_timeout * 1000))
                report["close_elapsed_seconds"] = round(time.time() - close_started, 2)
                if wait == WAIT_OBJECT_0:
                    report["exit_code_observed"] = get_exit_code(handle)
                    report["closed_cleanly"] = True
                else:
                    report["closed_cleanly"] = False
                    report["killed"] = bool(kernel32.TerminateProcess(handle, 1))
                    kernel32.WaitForSingleObject(handle, 5000)
                    report["exit_code_observed"] = get_exit_code(handle)
        else:
            report["error"] = "main_window_disappeared_during_settle"
            report["killed"] = bool(kernel32.TerminateProcess(handle, 1))
            kernel32.WaitForSingleObject(handle, 5000)
            report["exit_code_observed"] = get_exit_code(handle)
    except Exception:  # noqa: BLE001
        report["error"] = traceback.format_exc()
        if handle:
            try:
                kernel32.TerminateProcess(handle, 1)
                report["killed"] = True
            except Exception:
                pass
    finally:
        if handle:
            kernel32.CloseHandle(handle)
        report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        write_report(Path(args.report), report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
