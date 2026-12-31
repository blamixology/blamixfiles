"""Progress on the taskbar button (Windows), or the number of waiting transfers on the dock or
launcher icon where Qt can do that (macOS, some Linux desktops)."""
from __future__ import annotations

import sys

NONE, NORMAL, ERROR, PAUSED = 0, 2, 4, 8          # TBPFLAG
_taskbar = None


def _windows_taskbar():
    """The ITaskbarList3 COM object, with the two calls we need (Qt 6 no longer has them)."""
    import ctypes
    from ctypes import wintypes
    from uuid import UUID

    ole32 = ctypes.windll.ole32
    ole32.CoInitialize(None)
    clsid = (ctypes.c_byte * 16).from_buffer_copy(UUID("56FDF344-FD6D-11d0-958A-006097C9A090").bytes_le)
    iid = (ctypes.c_byte * 16).from_buffer_copy(UUID("ea1afb91-9e28-4b86-90e9-9e9f8a5eefaf").bytes_le)
    obj = ctypes.c_void_p()
    if ole32.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(obj)):
        return None
    table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents

    def method(index, *args):
        proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *args)
        fn = proto(table[index])
        return lambda *values: fn(obj, *values)
    method(3)()                                                     # HrInit
    return (method(9, wintypes.HWND, ctypes.c_ulonglong, ctypes.c_ulonglong),     # SetProgressValue
            method(10, wintypes.HWND, ctypes.c_int))                              # SetProgressState


def show(window, fraction: float | None, pending: int = 0, state: int = NORMAL) -> bool:
    """fraction None = take it away. False when this system offers nothing (or it failed)."""
    global _taskbar
    try:
        from PySide6.QtGui import QGuiApplication
        app = QGuiApplication.instance()
        if sys.platform != "win32":
            if not hasattr(app, "setBadgeNumber"):
                return False
            app.setBadgeNumber(0 if fraction is None else pending)
            return True
        if app.platformName() != "windows":             # offscreen: no real window behind winId()
            return False
        if _taskbar is None:
            _taskbar = _windows_taskbar() or False
        if not _taskbar:
            return False
        set_value, set_state = _taskbar
        handle = int(window.winId())
        if fraction is None:
            return set_state(handle, NONE) == 0
        ok = set_state(handle, state) == 0
        return set_value(handle, int(max(0.0, min(1.0, fraction)) * 1000), 1000) == 0 and ok
    except Exception:  # noqa: BLE001 (a decoration: never in the way of the transfers)
        return False
