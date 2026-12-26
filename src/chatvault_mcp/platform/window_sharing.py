# Copyright (C) 2026 chatvault-mcp contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Read-only macOS CoreGraphics window sharing state probe (zero dependencies)."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import sys

_COREFOUNDATION_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_COREGRAPHICS_PATH = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"

_K_CG_WINDOW_LIST_OPTION_ON_SCREEN_ONLY = 1 << 0
_K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS = 1 << 4
_K_CG_NULL_WINDOW_ID = 0

_K_CF_STRING_ENCODING_UTF8 = 0x08000100
_K_CF_NUMBER_SINT64_TYPE = 4
_K_CF_NUMBER_FLOAT64_TYPE = 6

_MIN_WINDOW_WIDTH = 120.0
_MIN_WINDOW_HEIGHT = 80.0
_MIN_WINDOW_ALPHA = 0.01

_KEY_NAMES = (
    "kCGWindowOwnerPID",
    "kCGWindowLayer",
    "kCGWindowAlpha",
    "kCGWindowSharingState",
    "kCGWindowBounds",
    "Width",
    "Height",
)


@dataclass(frozen=True)
class WindowSharingObservation:
    available: bool
    checked_windows: int
    unsharable_windows: int
    error: str | None = None


def probe_window_sharing(pid: int) -> WindowSharingObservation:
    """Inspect on-screen macOS WindowServer sharing state for `pid` without screen capture."""
    if sys.platform != "darwin":
        return WindowSharingObservation(available=False, checked_windows=0, unsharable_windows=0)
    if pid <= 0:
        return WindowSharingObservation(available=True, checked_windows=0, unsharable_windows=0)

    cf: ctypes.CDLL | None = None
    window_list: int | None = None
    key_refs: dict[str, int] = {}

    try:
        cf = ctypes.CDLL(_COREFOUNDATION_PATH)
        cg = ctypes.CDLL(_COREGRAPHICS_PATH)

        cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p

        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        cf.CFDictionaryGetValue.restype = ctypes.c_void_p
        cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p]
        cf.CFNumberGetValue.restype = ctypes.c_bool
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None
        cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFNumberGetTypeID.argtypes = []
        cf.CFNumberGetTypeID.restype = ctypes.c_ulong
        cf.CFDictionaryGetTypeID.argtypes = []
        cf.CFDictionaryGetTypeID.restype = ctypes.c_ulong

        num_type_id = cf.CFNumberGetTypeID()
        dict_type_id = cf.CFDictionaryGetTypeID()

        def _cf_int(ref: int | None) -> int | None:
            if not ref or cf.CFGetTypeID(ref) != num_type_id:
                return None
            out = ctypes.c_int64()
            if cf.CFNumberGetValue(ref, _K_CF_NUMBER_SINT64_TYPE, ctypes.byref(out)):
                return int(out.value)
            return None

        def _cf_float(ref: int | None) -> float | None:
            if not ref or cf.CFGetTypeID(ref) != num_type_id:
                return None
            out = ctypes.c_double()
            if cf.CFNumberGetValue(ref, _K_CF_NUMBER_FLOAT64_TYPE, ctypes.byref(out)):
                return float(out.value)
            return None

        for name in _KEY_NAMES:
            ref = cf.CFStringCreateWithCString(None, name.encode("utf-8"), _K_CF_STRING_ENCODING_UTF8)
            if not ref:
                return WindowSharingObservation(
                    available=False,
                    checked_windows=0,
                    unsharable_windows=0,
                    error="Failed to allocate CoreFoundation key string",
                )
            key_refs[name] = ref

        options = _K_CG_WINDOW_LIST_OPTION_ON_SCREEN_ONLY | _K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS
        window_list = cg.CGWindowListCopyWindowInfo(options, _K_CG_NULL_WINDOW_ID)
        if not window_list:
            return WindowSharingObservation(
                available=False,
                checked_windows=0,
                unsharable_windows=0,
                error="CGWindowListCopyWindowInfo returned NULL",
            )

        checked = 0
        unsharable = 0
        total = cf.CFArrayGetCount(window_list)
        for idx in range(total):
            entry = cf.CFArrayGetValueAtIndex(window_list, idx)
            if not entry or cf.CFGetTypeID(entry) != dict_type_id:
                continue

            owner_pid = _cf_int(cf.CFDictionaryGetValue(entry, key_refs["kCGWindowOwnerPID"]))
            if owner_pid != pid:
                continue

            layer = _cf_int(cf.CFDictionaryGetValue(entry, key_refs["kCGWindowLayer"]))
            if layer != 0:
                continue

            alpha = _cf_float(cf.CFDictionaryGetValue(entry, key_refs["kCGWindowAlpha"]))
            if alpha is not None and alpha <= _MIN_WINDOW_ALPHA:
                continue

            bounds = cf.CFDictionaryGetValue(entry, key_refs["kCGWindowBounds"])
            if bounds and cf.CFGetTypeID(bounds) == dict_type_id:
                width = _cf_float(cf.CFDictionaryGetValue(bounds, key_refs["Width"]))
                height = _cf_float(cf.CFDictionaryGetValue(bounds, key_refs["Height"]))
                if width is not None and height is not None:
                    if width < _MIN_WINDOW_WIDTH or height < _MIN_WINDOW_HEIGHT:
                        continue

            checked += 1
            sharing = _cf_int(cf.CFDictionaryGetValue(entry, key_refs["kCGWindowSharingState"]))
            if sharing == 0:
                unsharable += 1

        return WindowSharingObservation(
            available=True,
            checked_windows=checked,
            unsharable_windows=unsharable,
        )
    except Exception as exc:
        return WindowSharingObservation(
            available=False,
            checked_windows=0,
            unsharable_windows=0,
            error=str(exc),
        )
    finally:
        if cf is not None:
            if window_list:
                cf.CFRelease(window_list)
            for ref in key_refs.values():
                if ref:
                    cf.CFRelease(ref)


__all__ = ["WindowSharingObservation", "probe_window_sharing"]
