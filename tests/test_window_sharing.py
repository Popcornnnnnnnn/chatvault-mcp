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
"""Synthetic unit tests for CoreGraphics + Accessibility window sharing probes."""
from __future__ import annotations

import ctypes
from typing import Any

import pytest

from chatvault_mcp.platform import window_sharing as ws


_ALLOWED_READONLY_AX_ATTRS = frozenset(
    {"AXHidden", "AXWindows", "AXRole", "AXSubrole", "AXMinimized", "AXSize"}
)


class _FakeFunc:
    def __init__(self, impl: Any) -> None:
        self._impl = impl
        self.argtypes: list[Any] = []
        self.restype: Any = None

    def __call__(self, *args: Any) -> Any:
        return self._impl(*args)


class _FakeMacFrameworks:
    """In-memory CoreFoundation + CoreGraphics + ApplicationServices stub with refcount tracking."""

    TYPE_ARRAY = 10
    TYPE_BOOL = 11
    TYPE_STRING = 12
    TYPE_AX_VALUE = 13
    TYPE_ELEMENT = 14
    TYPE_DICT = 15
    TYPE_NUMBER = 16

    def __init__(
        self,
        *,
        trusted: bool = True,
        app_hidden: bool = False,
        windows: list[dict[str, Any]] | None = None,
        windows_err: int = 0,
        hidden_err: int = 0,
        session_dict: dict[str, Any] | None = None,
        cg_windows_by_options: dict[int, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.trusted = trusted
        self.app_hidden = app_hidden
        self.windows = windows if windows is not None else []
        self.windows_err = windows_err
        self.hidden_err = hidden_err
        self.session_dict = session_dict
        self.cg_windows_by_options = cg_windows_by_options or {}

        self._next_handle = 100
        self._objects: dict[int, tuple[int, Any]] = {}
        self._retained: set[int] = set()
        self.queried_attrs: list[str] = []
        self.created_app_pids: list[int] = []
        self.timeouts: list[float] = []
        self.cg_options_seen: list[int] = []

        self.cf = self._build_cf()
        self.cg = self._build_cg()
        self.asvc = self._build_asvc()

    def _alloc(self, type_id: int, value: Any, *, retained: bool = True) -> int:
        handle = self._next_handle
        self._next_handle += 1
        self._objects[handle] = (type_id, value)
        if retained:
            self._retained.add(handle)
        return handle

    def _alloc_value(self, value: Any, *, retained: bool = False) -> int:
        if isinstance(value, bool):
            return self._alloc(self.TYPE_BOOL, value, retained=retained)
        if isinstance(value, (int, float)):
            return self._alloc(self.TYPE_NUMBER, value, retained=retained)
        if isinstance(value, str):
            return self._alloc(self.TYPE_STRING, value, retained=retained)
        if isinstance(value, dict):
            mapping = {k: self._alloc_value(v, retained=False) for k, v in value.items()}
            return self._alloc(self.TYPE_DICT, mapping, retained=retained)
        raise AssertionError(f"Unsupported fake CF value: {value!r}")

    @property
    def leaked_handles(self) -> set[int]:
        return set(self._retained)

    def _build_cf(self) -> Any:
        fw = self

        def _dict_get(dict_ref: int, key_ref: int) -> int:
            key_name = fw._objects[key_ref][1]
            return fw._objects[dict_ref][1].get(key_name, 0)

        def _num_get(num_ref: int, num_type: int, out_ptr: Any) -> bool:
            val = fw._objects[num_ref][1]
            out_box = out_ptr._obj
            if num_type == ws._K_CF_NUMBER_SINT64_TYPE:
                out_box.value = int(val)
                return True
            if num_type == ws._K_CF_NUMBER_FLOAT64_TYPE:
                out_box.value = float(val)
                return True
            return False

        class _CF:
            CFStringCreateWithCString = _FakeFunc(
                lambda _alloc, raw, _enc: fw._alloc(fw.TYPE_STRING, raw.decode("utf-8"))
            )
            CFRelease = _FakeFunc(self._release)
            CFGetTypeID = _FakeFunc(lambda ref: fw._objects[ref][0])
            CFArrayGetTypeID = _FakeFunc(lambda: fw.TYPE_ARRAY)
            CFArrayGetCount = _FakeFunc(lambda ref: len(fw._objects[ref][1]))
            CFArrayGetValueAtIndex = _FakeFunc(lambda ref, idx: fw._objects[ref][1][idx])
            CFBooleanGetTypeID = _FakeFunc(lambda: fw.TYPE_BOOL)
            CFBooleanGetValue = _FakeFunc(lambda ref: bool(fw._objects[ref][1]))
            CFStringGetTypeID = _FakeFunc(lambda: fw.TYPE_STRING)
            CFEqual = _FakeFunc(lambda a, b: fw._objects[a] == fw._objects[b])
            CFDictionaryGetTypeID = _FakeFunc(lambda: fw.TYPE_DICT)
            CFDictionaryGetValue = _FakeFunc(_dict_get)
            CFNumberGetTypeID = _FakeFunc(lambda: fw.TYPE_NUMBER)
            CFNumberGetValue = _FakeFunc(_num_get)

        return _CF()

    def _release(self, ref: int) -> None:
        assert ref in self._retained, f"Double-release or releasing unowned handle {ref}"
        self._retained.remove(ref)

    def _build_cg(self) -> Any:
        fw = self

        def _copy_session() -> int:
            if fw.session_dict is None:
                return 0
            return fw._alloc_value(fw.session_dict, retained=True)

        def _copy_windows(options: int, _rel: int) -> int:
            fw.cg_options_seen.append(options)
            raw_entries = fw.cg_windows_by_options.get(options, [])
            dict_handles = [fw._alloc_value(item, retained=False) for item in raw_entries]
            return fw._alloc(fw.TYPE_ARRAY, dict_handles, retained=True)

        class _CG:
            CGSessionCopyCurrentDictionary = _FakeFunc(_copy_session)
            CGWindowListCopyWindowInfo = _FakeFunc(_copy_windows)

        return _CG()

    def _build_asvc(self) -> Any:
        fw = self

        def _create_app(pid: int) -> int:
            fw.created_app_pids.append(pid)
            return fw._alloc(fw.TYPE_ELEMENT, {"kind": "app", "pid": pid})

        def _set_timeout(_elem: int, timeout: float) -> int:
            fw.timeouts.append(timeout)
            return 0

        def _copy_attr(elem: int, attr_ref: int, out_ptr: Any) -> int:
            attr_name = fw._objects[attr_ref][1]
            fw.queried_attrs.append(attr_name)
            assert attr_name in _ALLOWED_READONLY_AX_ATTRS, f"Unexpected AX attribute: {attr_name}"

            _, target = fw._objects[elem]
            out_box = out_ptr._obj

            if target["kind"] == "app":
                if attr_name == "AXHidden":
                    if fw.hidden_err != 0:
                        return fw.hidden_err
                    out_box.value = fw._alloc(fw.TYPE_BOOL, fw.app_hidden)
                    return 0
                if attr_name == "AXWindows":
                    if fw.windows_err != 0:
                        return fw.windows_err
                    win_handles = [
                        fw._alloc(fw.TYPE_ELEMENT, {"kind": "window", "spec": spec}, retained=False)
                        for spec in fw.windows
                    ]
                    out_box.value = fw._alloc(fw.TYPE_ARRAY, win_handles)
                    return 0
                return ws._K_AX_ERROR_ATTRIBUTE_UNSUPPORTED

            spec = target["spec"]
            if attr_name in spec.get("errors", {}):
                return int(spec["errors"][attr_name])
            if attr_name not in spec:
                return ws._K_AX_ERROR_NO_VALUE
            val = spec[attr_name]
            if attr_name in ("AXRole", "AXSubrole"):
                out_box.value = fw._alloc(fw.TYPE_STRING, val)
                return 0
            if attr_name == "AXMinimized":
                out_box.value = fw._alloc(fw.TYPE_BOOL, bool(val))
                return 0
            if attr_name == "AXSize":
                out_box.value = fw._alloc(fw.TYPE_AX_VALUE, val)
                return 0
            return ws._K_AX_ERROR_ATTRIBUTE_UNSUPPORTED

        def _ax_value_get(ref: int, val_type: int, out_ptr: Any) -> bool:
            assert val_type == ws._K_AX_VALUE_TYPE_CGSIZE
            w, h = fw._objects[ref][1]
            size_struct = out_ptr._obj
            size_struct.width = float(w)
            size_struct.height = float(h)
            return True

        class _ASVC:
            AXIsProcessTrusted = _FakeFunc(lambda: fw.trusted)
            AXUIElementCreateApplication = _FakeFunc(_create_app)
            AXUIElementSetMessagingTimeout = _FakeFunc(_set_timeout)
            AXUIElementCopyAttributeValue = _FakeFunc(_copy_attr)
            AXValueGetTypeID = _FakeFunc(lambda: fw.TYPE_AX_VALUE)
            AXValueGetValue = _FakeFunc(_ax_value_get)

        return _ASVC()

    def cdll_loader(self, path: str) -> Any:
        if path == ws._COREFOUNDATION_PATH:
            return self.cf
        if path == ws._COREGRAPHICS_PATH:
            return self.cg
        if path == ws._APPLICATIONSERVICES_PATH:
            return self.asvc
        raise AssertionError(f"Unexpected CDLL load: {path}")


def _cg_win(
    pid: int,
    width: float,
    height: float,
    *,
    sharing: int = 1,
    layer: int = 0,
    alpha: float = 1.0,
) -> dict[str, Any]:
    return {
        "kCGWindowOwnerPID": pid,
        "kCGWindowLayer": layer,
        "kCGWindowAlpha": alpha,
        "kCGWindowSharingState": sharing,
        "kCGWindowBounds": {"Width": width, "Height": height},
    }


def test_probe_session_state_locked_and_headless(monkeypatch: pytest.MonkeyPatch) -> None:
    """_probe_session_state detects screen lock (CFBoolean or CFNumber) and missing GUI sessions without leaks."""
    # CFBoolean True
    fw_locked_bool = _FakeMacFrameworks(
        session_dict={
            "CGSSessionScreenIsLocked": True,
            "kCGSSessionOnConsoleKey": True,
            "kCGSessionLoginDoneKey": True,
        }
    )
    monkeypatch.setattr(ctypes, "CDLL", fw_locked_bool.cdll_loader)
    assert ws._probe_session_state() == ws._SessionState(
        gui_session_available=True, screen_locked=True
    )
    assert fw_locked_bool.leaked_handles == set()

    # CFNumber 1
    fw_locked_num = _FakeMacFrameworks(session_dict={"CGSSessionScreenIsLocked": 1})
    monkeypatch.setattr(ctypes, "CDLL", fw_locked_num.cdll_loader)
    assert ws._probe_session_state() == ws._SessionState(
        gui_session_available=True, screen_locked=True
    )
    assert fw_locked_num.leaked_handles == set()

    # NULL dictionary (no graphical session, e.g. SSH / headless daemon)
    fw_no_gui = _FakeMacFrameworks(session_dict=None)
    monkeypatch.setattr(ctypes, "CDLL", fw_no_gui.cdll_loader)
    assert ws._probe_session_state() == ws._SessionState(
        gui_session_available=False, screen_locked=False
    )
    assert fw_no_gui.leaked_handles == set()

    # Off-console session
    fw_off_console = _FakeMacFrameworks(
        session_dict={"kCGSSessionOnConsoleKey": False, "kCGSessionLoginDoneKey": True}
    )
    monkeypatch.setattr(ctypes, "CDLL", fw_off_console.cdll_loader)
    assert ws._probe_session_state() == ws._SessionState(
        gui_session_available=False, screen_locked=False
    )
    assert fw_off_console.leaked_handles == set()

    # Unlocked active desktop session
    fw_active = _FakeMacFrameworks(
        session_dict={"kCGSSessionOnConsoleKey": True, "kCGSessionLoginDoneKey": True}
    )
    monkeypatch.setattr(ctypes, "CDLL", fw_active.cdll_loader)
    assert ws._probe_session_state() == ws._SessionState(
        gui_session_available=True, screen_locked=False
    )
    assert fw_active.leaked_handles == set()


def test_probe_ax_windows_detects_hidden_standard_window_readonly_and_leak_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AX cross-check detects unminimized standard windows without reading titles or leaking CF refs."""
    fw = _FakeMacFrameworks(
        trusted=True,
        windows=[
            # Main chat window (~1166x947, unminimized): counts as visible standard window.
            {
                "AXRole": "AXWindow",
                "AXSubrole": "AXStandardWindow",
                "AXMinimized": False,
                "AXSize": (1166.0, 947.0),
            },
            # Small helper window (<120x80): ignored.
            {
                "AXRole": "AXWindow",
                "AXSubrole": "AXStandardWindow",
                "AXMinimized": False,
                "AXSize": (80.0, 40.0),
            },
            # Dialog window (non-standard subrole): ignored.
            {
                "AXRole": "AXWindow",
                "AXSubrole": "AXDialog",
                "AXMinimized": False,
                "AXSize": (500.0, 400.0),
            },
        ],
    )
    monkeypatch.setattr(ctypes, "CDLL", fw.cdll_loader)

    res = ws._probe_ax_windows(4242)
    assert res == ws._AxWindowProbe(
        trusted=True,
        visible_standard_windows=1,
        minimized_standard_windows=0,
        app_hidden=False,
        visible_window_sizes=((1166.0, 947.0),),
        indeterminate=False,
        error=None,
    )
    assert fw.created_app_pids == [4242]
    assert fw.timeouts == [ws._AX_TIMEOUT_SECONDS]
    assert fw.leaked_handles == set()
    assert set(fw.queried_attrs) <= _ALLOWED_READONLY_AX_ATTRS


def test_probe_ax_windows_only_ax_application_returns_indeterminate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When AXWindows returns entries with AXRole=AXApplication (zero AXWindow), return indeterminate."""
    fw = _FakeMacFrameworks(
        trusted=True,
        windows=[
            {"AXRole": "AXApplication"},
        ],
    )
    monkeypatch.setattr(ctypes, "CDLL", fw.cdll_loader)

    res = ws._probe_ax_windows(4242)
    assert res == ws._AxWindowProbe(
        trusted=True,
        visible_standard_windows=0,
        minimized_standard_windows=0,
        app_hidden=False,
        visible_window_sizes=(),
        indeterminate=True,
        error=None,
    )
    assert fw.leaked_handles == set()


def test_probe_ax_windows_minimized_and_app_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """Minimized standard windows and Cmd+H hidden apps are not misclassified as visible."""
    fw_min = _FakeMacFrameworks(
        trusted=True,
        windows=[
            {
                "AXRole": "AXWindow",
                "AXSubrole": "AXStandardWindow",
                "AXMinimized": True,
                "AXSize": (1166.0, 947.0),
            }
        ],
    )
    monkeypatch.setattr(ctypes, "CDLL", fw_min.cdll_loader)
    assert ws._probe_ax_windows(4242) == ws._AxWindowProbe(
        trusted=True,
        visible_standard_windows=0,
        minimized_standard_windows=1,
        app_hidden=False,
    )
    assert fw_min.leaked_handles == set()

    fw_hidden = _FakeMacFrameworks(
        trusted=True,
        app_hidden=True,
        windows=[
            {
                "AXRole": "AXWindow",
                "AXSubrole": "AXStandardWindow",
                "AXMinimized": False,
                "AXSize": (1166.0, 947.0),
            }
        ],
    )
    monkeypatch.setattr(ctypes, "CDLL", fw_hidden.cdll_loader)
    assert ws._probe_ax_windows(4242) == ws._AxWindowProbe(
        trusted=True,
        visible_standard_windows=0,
        minimized_standard_windows=0,
        app_hidden=True,
    )
    assert fw_hidden.leaked_handles == set()


def test_probe_ax_windows_untrusted_never_prompts_and_handles_api_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without Accessibility permission, probe returns trusted=False without creating AX elements."""
    fw_untrusted = _FakeMacFrameworks(trusted=False)
    monkeypatch.setattr(ctypes, "CDLL", fw_untrusted.cdll_loader)
    assert ws._probe_ax_windows(4242) == ws._AxWindowProbe(trusted=False)
    assert fw_untrusted.created_app_pids == []
    assert fw_untrusted.queried_attrs == []
    assert fw_untrusted.leaked_handles == set()

    fw_disabled = _FakeMacFrameworks(trusted=True, windows_err=ws._K_AX_ERROR_API_DISABLED)
    monkeypatch.setattr(ctypes, "CDLL", fw_disabled.cdll_loader)
    assert ws._probe_ax_windows(4242) == ws._AxWindowProbe(trusted=False)
    assert fw_disabled.leaked_handles == set()


def test_probe_ax_windows_no_value_and_api_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """kAXErrorNoValue means zero windows (not an error); other AXErrors populate error."""
    fw_empty = _FakeMacFrameworks(trusted=True, windows_err=ws._K_AX_ERROR_NO_VALUE)
    monkeypatch.setattr(ctypes, "CDLL", fw_empty.cdll_loader)
    assert ws._probe_ax_windows(4242) == ws._AxWindowProbe(trusted=True)
    assert fw_empty.leaked_handles == set()

    fw_err = _FakeMacFrameworks(trusted=True, windows_err=-25204)
    monkeypatch.setattr(ctypes, "CDLL", fw_err.cdll_loader)
    res = ws._probe_ax_windows(4242)
    assert res.trusted is True
    assert res.error == "AXWindows query failed (AXError -25204)"
    assert fw_err.leaked_handles == set()


def test_probe_window_sharing_end_to_end_spaces_and_hidden_via_fake_frameworks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full ctypes flow distinguishes other-Space windows from capture-hidden windows without false-matching small windows."""
    monkeypatch.setattr(ws.sys, "platform", "darwin")
    on_screen_opts = (
        ws._K_CG_WINDOW_LIST_OPTION_ON_SCREEN_ONLY | ws._K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS
    )
    all_opts = ws._K_CG_WINDOW_LIST_OPTION_ALL | ws._K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS
    active_session = {"kCGSSessionOnConsoleKey": True, "kCGSessionLoginDoneKey": True}
    aux_windows = [
        _cg_win(4242, 113.0, 146.0, sharing=1),
        _cg_win(4242, 280.0, 380.0, sharing=1),
        _cg_win(4242, 1728.0, 33.0, sharing=1),
    ]
    ax_main = [
        {
            "AXRole": "AXWindow",
            "AXSubrole": "AXStandardWindow",
            "AXMinimized": False,
            "AXSize": (1166.0, 947.0),
        }
    ]

    # 1. Screen locked -> stops immediately without touching CGWindowList or AX.
    fw_locked = _FakeMacFrameworks(
        trusted=True,
        session_dict={"CGSSessionScreenIsLocked": 1, "kCGSSessionOnConsoleKey": True},
        windows=[{"AXRole": "AXApplication"}],
    )
    monkeypatch.setattr(ctypes, "CDLL", fw_locked.cdll_loader)
    obs_locked = ws.probe_window_sharing(4242)
    assert obs_locked == ws.WindowSharingObservation(
        available=True,
        checked_windows=0,
        unsharable_windows=0,
        screen_locked=True,
        gui_session_available=True,
    )
    assert fw_locked.cg_options_seen == []
    assert fw_locked.created_app_pids == []
    assert fw_locked.leaked_handles == set()

    # 2. Window on another Space (sharable): absent from OnScreenOnly, present in OptionAll alongside aux windows.
    fw_other_space_ok = _FakeMacFrameworks(
        trusted=True,
        session_dict=active_session,
        windows=ax_main,
        cg_windows_by_options={
            on_screen_opts: [],
            all_opts: aux_windows + [_cg_win(4242, 1166.0, 947.0, sharing=1)],
        },
    )
    monkeypatch.setattr(ctypes, "CDLL", fw_other_space_ok.cdll_loader)
    obs_other_ok = ws.probe_window_sharing(4242)
    assert obs_other_ok == ws.WindowSharingObservation(
        available=True,
        checked_windows=1,
        unsharable_windows=0,
        ax_checked=True,
        ax_trusted=True,
        ax_visible_windows=1,
        ax_minimized_windows=0,
        hidden_from_window_list=False,
        window_on_other_space=True,
    )
    assert fw_other_space_ok.cg_options_seen == [on_screen_opts, all_opts]
    assert fw_other_space_ok.leaked_handles == set()

    # 3. Window on another Space with kCGWindowSharingState=0: reads sharing state accurately.
    fw_other_space_blocked = _FakeMacFrameworks(
        trusted=True,
        session_dict=active_session,
        windows=ax_main,
        cg_windows_by_options={
            on_screen_opts: [],
            all_opts: aux_windows + [_cg_win(4242, 1166.0, 947.0, sharing=0)],
        },
    )
    monkeypatch.setattr(ctypes, "CDLL", fw_other_space_blocked.cdll_loader)
    obs_other_blocked = ws.probe_window_sharing(4242)
    assert obs_other_blocked.window_on_other_space is True
    assert obs_other_blocked.hidden_from_window_list is False
    assert obs_other_blocked.checked_windows == 1
    assert obs_other_blocked.unsharable_windows == 1
    assert fw_other_space_blocked.leaked_handles == set()

    # 4. Truly hidden from CGWindowList: absent from BOTH OnScreenOnly and OptionAll (even though
    #    113x146, 280x380, and 1728x33 aux windows exist in OptionAll!).
    fw_hidden = _FakeMacFrameworks(
        trusted=True,
        session_dict=active_session,
        windows=ax_main,
        cg_windows_by_options={
            on_screen_opts: [],
            all_opts: aux_windows,
        },
    )
    monkeypatch.setattr(ctypes, "CDLL", fw_hidden.cdll_loader)
    obs_hidden = ws.probe_window_sharing(4242)
    assert obs_hidden == ws.WindowSharingObservation(
        available=True,
        checked_windows=0,
        unsharable_windows=0,
        ax_checked=True,
        ax_trusted=True,
        ax_visible_windows=1,
        ax_minimized_windows=0,
        hidden_from_window_list=True,
        window_on_other_space=False,
    )
    assert fw_hidden.leaked_handles == set()


def test_probe_window_sharing_all_states(monkeypatch: pytest.MonkeyPatch) -> None:
    """probe_window_sharing covers sharable, unsharable, hidden, other-space, minimized, not-running, untrusted, locked, AXApplication, non-macOS."""
    # 1. Non-macOS
    monkeypatch.setattr(ws.sys, "platform", "linux")
    assert ws.probe_window_sharing(4242) == ws.WindowSharingObservation(
        available=False,
        checked_windows=0,
        unsharable_windows=0,
    )

    monkeypatch.setattr(ws.sys, "platform", "darwin")

    # 2. Not running (pid <= 0)
    ax_calls = 0

    def _fail_if_ax_called(_pid: int) -> ws._AxWindowProbe:
        nonlocal ax_calls
        ax_calls += 1
        raise AssertionError("AX cross-check should not be called")

    monkeypatch.setattr(ws, "_probe_ax_windows", _fail_if_ax_called)
    assert ws.probe_window_sharing(0) == ws.WindowSharingObservation(
        available=True,
        checked_windows=0,
        unsharable_windows=0,
    )

    # 3. Screen locked & no GUI session
    monkeypatch.setattr(
        ws,
        "_probe_session_state",
        lambda: ws._SessionState(gui_session_available=True, screen_locked=True),
    )
    assert ws.probe_window_sharing(4242).screen_locked is True

    monkeypatch.setattr(
        ws,
        "_probe_session_state",
        lambda: ws._SessionState(gui_session_available=False, screen_locked=False),
    )
    assert ws.probe_window_sharing(4242).gui_session_available is False

    # Active unlocked session for remaining cases.
    monkeypatch.setattr(
        ws,
        "_probe_session_state",
        lambda: ws._SessionState(gui_session_available=True, screen_locked=False),
    )

    # 4. Sharable on current Space (AX skipped)
    monkeypatch.setattr(
        ws,
        "_probe_cg_window_list",
        lambda _pid, *, on_screen_only=True: (
            True,
            [ws._CGWindowEntry(width=1166.0, height=947.0, sharing_state=1)],
            None,
        ),
    )
    assert ws.probe_window_sharing(4242) == ws.WindowSharingObservation(
        available=True,
        checked_windows=1,
        unsharable_windows=0,
    )

    # 5. Marked unsharable on current Space (AX skipped)
    monkeypatch.setattr(
        ws,
        "_probe_cg_window_list",
        lambda _pid, *, on_screen_only=True: (
            True,
            [
                ws._CGWindowEntry(width=1166.0, height=947.0, sharing_state=1),
                ws._CGWindowEntry(width=900.0, height=700.0, sharing_state=0),
            ],
            None,
        ),
    )
    assert ws.probe_window_sharing(4242) == ws.WindowSharingObservation(
        available=True,
        checked_windows=2,
        unsharable_windows=1,
    )
    assert ax_calls == 0

    # 6. AXWindows returned only AXApplication -> indeterminate (not "no windows")
    monkeypatch.setattr(
        ws,
        "_probe_cg_window_list",
        lambda _pid, *, on_screen_only=True: (True, [], None),
    )
    monkeypatch.setattr(
        ws,
        "_probe_ax_windows",
        lambda _pid: ws._AxWindowProbe(trusted=True, indeterminate=True),
    )
    obs_indet = ws.probe_window_sharing(4242)
    assert obs_indet.ax_checked is True
    assert obs_indet.ax_trusted is True
    assert obs_indet.ax_indeterminate is True
    assert obs_indet.hidden_from_window_list is False

    # 7. Hidden from both OnScreenOnly and OptionAll
    monkeypatch.setattr(
        ws,
        "_probe_ax_windows",
        lambda _pid: ws._AxWindowProbe(
            trusted=True,
            visible_standard_windows=1,
            visible_window_sizes=((1166.0, 947.0),),
        ),
    )
    monkeypatch.setattr(
        ws,
        "_probe_cg_window_list",
        lambda _pid, *, on_screen_only=True: (
            (True, [], None)
            if on_screen_only
            else (
                True,
                [ws._CGWindowEntry(width=280.0, height=380.0, sharing_state=1)],
                None,
            )
        ),
    )
    obs_hidden = ws.probe_window_sharing(4242)
    assert obs_hidden.hidden_from_window_list is True
    assert obs_hidden.window_on_other_space is False

    # 8. Minimized
    monkeypatch.setattr(
        ws,
        "_probe_ax_windows",
        lambda _pid: ws._AxWindowProbe(
            trusted=True, visible_standard_windows=0, minimized_standard_windows=1
        ),
    )
    obs_min = ws.probe_window_sharing(4242)
    assert obs_min.hidden_from_window_list is False
    assert obs_min.ax_checked is True
    assert obs_min.ax_trusted is True
    assert obs_min.ax_minimized_windows == 1

    # 9. No Accessibility permission
    monkeypatch.setattr(
        ws,
        "_probe_ax_windows",
        lambda _pid: ws._AxWindowProbe(trusted=False),
    )
    obs_no_ax = ws.probe_window_sharing(4242)
    assert obs_no_ax.hidden_from_window_list is False
    assert obs_no_ax.ax_checked is True
    assert obs_no_ax.ax_trusted is False
    assert obs_no_ax.ax_error is None
