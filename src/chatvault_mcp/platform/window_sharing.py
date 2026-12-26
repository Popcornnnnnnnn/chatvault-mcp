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

"""Read-only macOS CoreGraphics + Accessibility window sharing state probe (zero dependencies)."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import sys

_COREFOUNDATION_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_COREGRAPHICS_PATH = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
_APPLICATIONSERVICES_PATH = (
    "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
)

_K_CG_WINDOW_LIST_OPTION_ALL = 0
_K_CG_WINDOW_LIST_OPTION_ON_SCREEN_ONLY = 1 << 0
_K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS = 1 << 4
_K_CG_NULL_WINDOW_ID = 0

_K_CF_STRING_ENCODING_UTF8 = 0x08000100
_K_CF_NUMBER_SINT64_TYPE = 4
_K_CF_NUMBER_FLOAT64_TYPE = 6

_K_AX_ERROR_SUCCESS = 0
_K_AX_ERROR_ATTRIBUTE_UNSUPPORTED = -25205
_K_AX_ERROR_API_DISABLED = -25211
_K_AX_ERROR_NO_VALUE = -25212
_K_AX_VALUE_TYPE_CGSIZE = 2
_AX_TIMEOUT_SECONDS = 1.0

_MIN_WINDOW_WIDTH = 120.0
_MIN_WINDOW_HEIGHT = 80.0
_MIN_WINDOW_ALPHA = 0.01
_SIZE_MATCH_TOLERANCE = 2.0

_SESSION_KEY_NAMES = (
    "CGSSessionScreenIsLocked",
    "kCGSSessionOnConsoleKey",
    "kCGSessionLoginDoneKey",
)

_KEY_NAMES = (
    "kCGWindowOwnerPID",
    "kCGWindowLayer",
    "kCGWindowAlpha",
    "kCGWindowSharingState",
    "kCGWindowBounds",
    "Width",
    "Height",
)

# Strictly read-only structural/geometry/state attributes; never read titles or text content.
_AX_KEY_NAMES = (
    "AXHidden",
    "AXWindows",
    "AXRole",
    "AXSubrole",
    "AXMinimized",
    "AXSize",
    "AXWindow",
    "AXStandardWindow",
)


class _CGSize(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


@dataclass(frozen=True)
class WindowSharingObservation:
    available: bool
    checked_windows: int
    unsharable_windows: int
    error: str | None = None
    ax_checked: bool = False
    ax_trusted: bool | None = None
    ax_visible_windows: int = 0
    ax_minimized_windows: int = 0
    ax_app_hidden: bool = False
    hidden_from_window_list: bool = False
    ax_error: str | None = None
    screen_locked: bool = False
    gui_session_available: bool = True
    ax_indeterminate: bool = False
    window_on_other_space: bool = False


@dataclass(frozen=True)
class _SessionState:
    gui_session_available: bool
    screen_locked: bool
    error: str | None = None


@dataclass(frozen=True)
class _CGWindowEntry:
    width: float | None
    height: float | None
    sharing_state: int | None


@dataclass(frozen=True)
class _AxWindowProbe:
    trusted: bool | None
    visible_standard_windows: int = 0
    minimized_standard_windows: int = 0
    app_hidden: bool = False
    visible_window_sizes: tuple[tuple[float, float] | None, ...] = ()
    indeterminate: bool = False
    error: str | None = None


def _probe_session_state() -> _SessionState:
    """Read-only check for macOS GUI session availability and screen lock state."""
    cf: ctypes.CDLL | None = None
    session_dict: int | None = None
    key_refs: dict[str, int] = {}

    try:
        cf = ctypes.CDLL(_COREFOUNDATION_PATH)
        cg = ctypes.CDLL(_COREGRAPHICS_PATH)

        cg.CGSessionCopyCurrentDictionary.argtypes = []
        cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p

        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        cf.CFDictionaryGetValue.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None
        cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFDictionaryGetTypeID.argtypes = []
        cf.CFDictionaryGetTypeID.restype = ctypes.c_ulong
        cf.CFBooleanGetTypeID.argtypes = []
        cf.CFBooleanGetTypeID.restype = ctypes.c_ulong
        cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        cf.CFBooleanGetValue.restype = ctypes.c_bool
        cf.CFNumberGetTypeID.argtypes = []
        cf.CFNumberGetTypeID.restype = ctypes.c_ulong
        cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p]
        cf.CFNumberGetValue.restype = ctypes.c_bool

        dict_type_id = cf.CFDictionaryGetTypeID()
        bool_type_id = cf.CFBooleanGetTypeID()
        num_type_id = cf.CFNumberGetTypeID()

        session_dict = cg.CGSessionCopyCurrentDictionary()
        if not session_dict or cf.CFGetTypeID(session_dict) != dict_type_id:
            return _SessionState(gui_session_available=False, screen_locked=False)

        for name in _SESSION_KEY_NAMES:
            ref = cf.CFStringCreateWithCString(
                None, name.encode("utf-8"), _K_CF_STRING_ENCODING_UTF8
            )
            if not ref:
                return _SessionState(
                    gui_session_available=True,
                    screen_locked=False,
                    error="Failed to allocate CoreFoundation session key string",
                )
            key_refs[name] = ref

        def _cf_flag(ref: int | None) -> bool | None:
            if not ref:
                return None
            tid = cf.CFGetTypeID(ref)
            if tid == bool_type_id:
                return bool(cf.CFBooleanGetValue(ref))
            if tid == num_type_id:
                out = ctypes.c_int64()
                if cf.CFNumberGetValue(ref, _K_CF_NUMBER_SINT64_TYPE, ctypes.byref(out)):
                    return bool(out.value)
            return None

        locked = _cf_flag(
            cf.CFDictionaryGetValue(session_dict, key_refs["CGSSessionScreenIsLocked"])
        )
        if locked is True:
            return _SessionState(gui_session_available=True, screen_locked=True)

        on_console = _cf_flag(
            cf.CFDictionaryGetValue(session_dict, key_refs["kCGSSessionOnConsoleKey"])
        )
        if on_console is False:
            return _SessionState(gui_session_available=False, screen_locked=False)

        login_done = _cf_flag(
            cf.CFDictionaryGetValue(session_dict, key_refs["kCGSessionLoginDoneKey"])
        )
        if login_done is False:
            return _SessionState(gui_session_available=False, screen_locked=False)

        return _SessionState(gui_session_available=True, screen_locked=False)
    except Exception as exc:
        return _SessionState(gui_session_available=True, screen_locked=False, error=str(exc))
    finally:
        if cf is not None:
            if session_dict:
                cf.CFRelease(session_dict)
            for ref in key_refs.values():
                if ref:
                    cf.CFRelease(ref)


def _probe_cg_window_list(
    pid: int, *, on_screen_only: bool = True
) -> tuple[bool, list[_CGWindowEntry], str | None]:
    """Query CoreGraphics windows for `pid` without screen capture or reading titles."""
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
            ref = cf.CFStringCreateWithCString(
                None, name.encode("utf-8"), _K_CF_STRING_ENCODING_UTF8
            )
            if not ref:
                return False, [], "Failed to allocate CoreFoundation key string"
            key_refs[name] = ref

        base_option = (
            _K_CG_WINDOW_LIST_OPTION_ON_SCREEN_ONLY
            if on_screen_only
            else _K_CG_WINDOW_LIST_OPTION_ALL
        )
        options = base_option | _K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS
        window_list = cg.CGWindowListCopyWindowInfo(options, _K_CG_NULL_WINDOW_ID)
        if not window_list:
            return False, [], "CGWindowListCopyWindowInfo returned NULL"

        entries: list[_CGWindowEntry] = []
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

            width: float | None = None
            height: float | None = None
            bounds = cf.CFDictionaryGetValue(entry, key_refs["kCGWindowBounds"])
            if bounds and cf.CFGetTypeID(bounds) == dict_type_id:
                width = _cf_float(cf.CFDictionaryGetValue(bounds, key_refs["Width"]))
                height = _cf_float(cf.CFDictionaryGetValue(bounds, key_refs["Height"]))
                if width is not None and height is not None:
                    if width < _MIN_WINDOW_WIDTH or height < _MIN_WINDOW_HEIGHT:
                        continue

            sharing = _cf_int(cf.CFDictionaryGetValue(entry, key_refs["kCGWindowSharingState"]))
            entries.append(_CGWindowEntry(width=width, height=height, sharing_state=sharing))

        return True, entries, None
    except Exception as exc:
        return False, [], str(exc)
    finally:
        if cf is not None:
            if window_list:
                cf.CFRelease(window_list)
            for ref in key_refs.values():
                if ref:
                    cf.CFRelease(ref)


def _probe_ax_windows(pid: int) -> _AxWindowProbe:
    """Read-only macOS Accessibility cross-check for standard windows of `pid`.

    Never prompts for Accessibility permission, never activates/moves/clicks windows,
    and never reads window titles or text content.
    """
    cf: ctypes.CDLL | None = None
    app_ref: int | None = None
    windows_ref: int | None = None
    ax_refs: dict[str, int] = {}
    trusted_state: bool | None = None

    try:
        cf = ctypes.CDLL(_COREFOUNDATION_PATH)
        asvc = ctypes.CDLL(_APPLICATIONSERVICES_PATH)

        asvc.AXIsProcessTrusted.argtypes = []
        asvc.AXIsProcessTrusted.restype = ctypes.c_bool
        asvc.AXUIElementCreateApplication.argtypes = [ctypes.c_int32]
        asvc.AXUIElementCreateApplication.restype = ctypes.c_void_p
        asvc.AXUIElementSetMessagingTimeout.argtypes = [ctypes.c_void_p, ctypes.c_float]
        asvc.AXUIElementSetMessagingTimeout.restype = ctypes.c_int32
        asvc.AXUIElementCopyAttributeValue.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        asvc.AXUIElementCopyAttributeValue.restype = ctypes.c_int32
        asvc.AXValueGetTypeID.argtypes = []
        asvc.AXValueGetTypeID.restype = ctypes.c_ulong
        asvc.AXValueGetValue.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
        asvc.AXValueGetValue.restype = ctypes.c_bool

        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None
        cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFArrayGetTypeID.argtypes = []
        cf.CFArrayGetTypeID.restype = ctypes.c_ulong
        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        cf.CFBooleanGetTypeID.argtypes = []
        cf.CFBooleanGetTypeID.restype = ctypes.c_ulong
        cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        cf.CFBooleanGetValue.restype = ctypes.c_bool
        cf.CFStringGetTypeID.argtypes = []
        cf.CFStringGetTypeID.restype = ctypes.c_ulong
        cf.CFEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        cf.CFEqual.restype = ctypes.c_bool

        # Non-prompting trust check (never triggers a macOS permission popup).
        if not bool(asvc.AXIsProcessTrusted()):
            return _AxWindowProbe(trusted=False)
        trusted_state = True

        for name in _AX_KEY_NAMES:
            ref = cf.CFStringCreateWithCString(
                None, name.encode("utf-8"), _K_CF_STRING_ENCODING_UTF8
            )
            if not ref:
                return _AxWindowProbe(
                    trusted=True, error="Failed to allocate Accessibility key string"
                )
            ax_refs[name] = ref

        app_ref = asvc.AXUIElementCreateApplication(pid)
        if not app_ref:
            return _AxWindowProbe(
                trusted=True, error="AXUIElementCreateApplication returned NULL"
            )
        asvc.AXUIElementSetMessagingTimeout(app_ref, _AX_TIMEOUT_SECONDS)

        array_type_id = cf.CFArrayGetTypeID()
        bool_type_id = cf.CFBooleanGetTypeID()
        str_type_id = cf.CFStringGetTypeID()
        ax_value_type_id = asvc.AXValueGetTypeID()

        def _copy_attr(elem: int, key_name: str) -> tuple[int, int]:
            out = ctypes.c_void_p()
            err = int(
                asvc.AXUIElementCopyAttributeValue(elem, ax_refs[key_name], ctypes.byref(out))
            )
            if err != _K_AX_ERROR_SUCCESS:
                return err, 0
            return err, int(out.value or 0)

        err, hidden_val = _copy_attr(app_ref, "AXHidden")
        try:
            if err == _K_AX_ERROR_API_DISABLED:
                return _AxWindowProbe(trusted=False)
            if (
                err == _K_AX_ERROR_SUCCESS
                and hidden_val
                and cf.CFGetTypeID(hidden_val) == bool_type_id
                and bool(cf.CFBooleanGetValue(hidden_val))
            ):
                return _AxWindowProbe(trusted=True, app_hidden=True)
        finally:
            if hidden_val:
                cf.CFRelease(hidden_val)

        err, windows_ref = _copy_attr(app_ref, "AXWindows")
        if err == _K_AX_ERROR_API_DISABLED:
            return _AxWindowProbe(trusted=False)
        if err in (_K_AX_ERROR_NO_VALUE, _K_AX_ERROR_ATTRIBUTE_UNSUPPORTED):
            return _AxWindowProbe(trusted=True)
        if err != _K_AX_ERROR_SUCCESS:
            return _AxWindowProbe(trusted=True, error=f"AXWindows query failed (AXError {err})")
        if not windows_ref or cf.CFGetTypeID(windows_ref) != array_type_id:
            return _AxWindowProbe(trusted=True)

        visible_count = 0
        minimized_count = 0
        window_role_count = 0
        visible_sizes: list[tuple[float, float] | None] = []
        total = cf.CFArrayGetCount(windows_ref)
        for idx in range(total):
            win = cf.CFArrayGetValueAtIndex(windows_ref, idx)
            if not win:
                continue

            role_err, role_val = _copy_attr(win, "AXRole")
            try:
                if role_err == _K_AX_ERROR_API_DISABLED:
                    return _AxWindowProbe(trusted=False)
                is_window = bool(
                    role_err == _K_AX_ERROR_SUCCESS
                    and role_val
                    and cf.CFGetTypeID(role_val) == str_type_id
                    and cf.CFEqual(role_val, ax_refs["AXWindow"])
                )
            finally:
                if role_val:
                    cf.CFRelease(role_val)
            if not is_window:
                continue
            window_role_count += 1

            subrole_err, subrole_val = _copy_attr(win, "AXSubrole")
            try:
                if subrole_err == _K_AX_ERROR_API_DISABLED:
                    return _AxWindowProbe(trusted=False)
                is_standard = bool(
                    subrole_err == _K_AX_ERROR_SUCCESS
                    and subrole_val
                    and cf.CFGetTypeID(subrole_val) == str_type_id
                    and cf.CFEqual(subrole_val, ax_refs["AXStandardWindow"])
                )
            finally:
                if subrole_val:
                    cf.CFRelease(subrole_val)
            if not is_standard:
                continue

            min_err, min_val = _copy_attr(win, "AXMinimized")
            try:
                if min_err == _K_AX_ERROR_API_DISABLED:
                    return _AxWindowProbe(trusted=False)
                is_minimized = bool(
                    min_err == _K_AX_ERROR_SUCCESS
                    and min_val
                    and cf.CFGetTypeID(min_val) == bool_type_id
                    and cf.CFBooleanGetValue(min_val)
                )
            finally:
                if min_val:
                    cf.CFRelease(min_val)
            if is_minimized:
                minimized_count += 1
                continue

            size_err, size_val = _copy_attr(win, "AXSize")
            too_small = False
            parsed_size: tuple[float, float] | None = None
            try:
                if size_err == _K_AX_ERROR_API_DISABLED:
                    return _AxWindowProbe(trusted=False)
                if (
                    size_err == _K_AX_ERROR_SUCCESS
                    and size_val
                    and cf.CFGetTypeID(size_val) == ax_value_type_id
                ):
                    size = _CGSize()
                    if asvc.AXValueGetValue(size_val, _K_AX_VALUE_TYPE_CGSIZE, ctypes.byref(size)):
                        if size.width < _MIN_WINDOW_WIDTH or size.height < _MIN_WINDOW_HEIGHT:
                            too_small = True
                        else:
                            parsed_size = (float(size.width), float(size.height))
            finally:
                if size_val:
                    cf.CFRelease(size_val)
            if too_small:
                continue

            visible_count += 1
            visible_sizes.append(parsed_size)

        # If AXWindows returned elements but none had AXRole == AXWindow (e.g. locked screen
        # returning AXApplication placeholders), report indeterminate instead of "no windows".
        if total > 0 and window_role_count == 0:
            return _AxWindowProbe(trusted=True, indeterminate=True)

        return _AxWindowProbe(
            trusted=True,
            visible_standard_windows=visible_count,
            minimized_standard_windows=minimized_count,
            app_hidden=False,
            visible_window_sizes=tuple(visible_sizes),
        )
    except Exception as exc:
        return _AxWindowProbe(trusted=trusted_state, error=str(exc))
    finally:
        if cf is not None:
            if windows_ref:
                cf.CFRelease(windows_ref)
            if app_ref:
                cf.CFRelease(app_ref)
            for ref in ax_refs.values():
                if ref:
                    cf.CFRelease(ref)


def probe_window_sharing(pid: int) -> WindowSharingObservation:
    """Inspect macOS WindowServer sharing state for `pid` without screen capture."""
    if sys.platform != "darwin":
        return WindowSharingObservation(available=False, checked_windows=0, unsharable_windows=0)
    if pid <= 0:
        return WindowSharingObservation(available=True, checked_windows=0, unsharable_windows=0)

    session = _probe_session_state()
    if session.screen_locked:
        return WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            screen_locked=True,
            gui_session_available=session.gui_session_available,
        )
    if not session.gui_session_available:
        return WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            screen_locked=False,
            gui_session_available=False,
        )

    available, on_screen_entries, error = _probe_cg_window_list(pid, on_screen_only=True)
    if not available:
        return WindowSharingObservation(
            available=False,
            checked_windows=0,
            unsharable_windows=0,
            error=error,
        )

    checked = len(on_screen_entries)
    if checked > 0:
        unsharable = sum(1 for entry in on_screen_entries if entry.sharing_state == 0)
        return WindowSharingObservation(
            available=True,
            checked_windows=checked,
            unsharable_windows=unsharable,
        )

    ax = _probe_ax_windows(pid)
    if (
        ax.trusted is not True
        or ax.error is not None
        or ax.indeterminate
        or ax.app_hidden
        or ax.visible_standard_windows == 0
    ):
        return WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            ax_checked=True,
            ax_trusted=ax.trusted,
            ax_visible_windows=ax.visible_standard_windows,
            ax_minimized_windows=ax.minimized_standard_windows,
            ax_app_hidden=ax.app_hidden,
            hidden_from_window_list=False,
            ax_error=ax.error,
            ax_indeterminate=ax.indeterminate,
        )

    # Cross-check against kCGWindowListOptionAll so windows on another Space or Fullscreen
    # Space are not misclassified as capture-hidden. Match strictly by size (never titles).
    all_ok, all_entries, all_err = _probe_cg_window_list(pid, on_screen_only=False)
    if not all_ok:
        return WindowSharingObservation(
            available=True,
            checked_windows=0,
            unsharable_windows=0,
            ax_checked=True,
            ax_trusted=True,
            ax_visible_windows=ax.visible_standard_windows,
            ax_minimized_windows=ax.minimized_standard_windows,
            hidden_from_window_list=False,
            ax_error=all_err,
            ax_indeterminate=True,
        )

    ax_sizes = (
        ax.visible_window_sizes
        if len(ax.visible_window_sizes) == ax.visible_standard_windows
        else (None,) * ax.visible_standard_windows
    )
    used_indices: set[int] = set()
    matched_entries: list[_CGWindowEntry] = []
    truly_hidden = 0
    unmatchable_no_size = 0

    for ax_size in ax_sizes:
        if ax_size is None:
            if not all_entries:
                truly_hidden += 1
            else:
                unmatchable_no_size += 1
            continue
        ax_w, ax_h = ax_size
        match_idx: int | None = None
        for idx, entry in enumerate(all_entries):
            if idx in used_indices:
                continue
            if entry.width is None or entry.height is None:
                continue
            if (
                abs(entry.width - ax_w) <= _SIZE_MATCH_TOLERANCE
                and abs(entry.height - ax_h) <= _SIZE_MATCH_TOLERANCE
            ):
                match_idx = idx
                break
        if match_idx is not None:
            used_indices.add(match_idx)
            matched_entries.append(all_entries[match_idx])
        else:
            truly_hidden += 1

    matched_checked = len(matched_entries)
    matched_unsharable = sum(1 for entry in matched_entries if entry.sharing_state == 0)

    if truly_hidden > 0:
        return WindowSharingObservation(
            available=True,
            checked_windows=matched_checked,
            unsharable_windows=matched_unsharable,
            ax_checked=True,
            ax_trusted=True,
            ax_visible_windows=ax.visible_standard_windows,
            ax_minimized_windows=ax.minimized_standard_windows,
            hidden_from_window_list=True,
            window_on_other_space=matched_checked > 0,
        )

    if matched_checked > 0:
        return WindowSharingObservation(
            available=True,
            checked_windows=matched_checked,
            unsharable_windows=matched_unsharable,
            ax_checked=True,
            ax_trusted=True,
            ax_visible_windows=ax.visible_standard_windows,
            ax_minimized_windows=ax.minimized_standard_windows,
            hidden_from_window_list=False,
            window_on_other_space=True,
        )

    return WindowSharingObservation(
        available=True,
        checked_windows=0,
        unsharable_windows=0,
        ax_checked=True,
        ax_trusted=True,
        ax_visible_windows=ax.visible_standard_windows,
        ax_minimized_windows=ax.minimized_standard_windows,
        hidden_from_window_list=False,
        ax_indeterminate=unmatchable_no_size > 0,
    )


__all__ = ["WindowSharingObservation", "probe_window_sharing"]
