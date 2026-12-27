"""Semantic UI access over UI Automation (Windows): the counterpart of the AT-SPI ``Desktop``.

Plain ctypes COM, no extra packages. One ``FindAllBuildCache`` per window returns every
on-screen element with all needed properties, so a read is a single cross-process call.
Method numbers are vtable slots from UIAutomationClient.h.

Imports cleanly on other systems; Win32 is touched only once a ``UiaDesktop`` is used.
"""

from __future__ import annotations

import ctypes
import ntpath
import time
import uuid
from dataclasses import dataclass
from typing import Any

from . import a11y
from .a11y import (
    ACTIVE, CHECKED, EXPANDED, FOCUSED, PRESSED, SELECTED, SENSITIVE, SHOWING,
    A11yUnavailable, BaseDesktop, ElementNotFound, Node, Snapshot, Window, clean_text,
)

CLSID_CUIAutomation8 = "e22ad333-b25f-460c-83d0-0581107395c9"
CLSID_CUIAutomation = "ff48dba4-60ef-4201-aa87-54103eef594e"
IID_IUIAutomation2 = "34723aff-0c9d-49d0-9896-7ab52df8cd8a"
IID_IUIAutomation = "30cbe57d-d9d0-452a-ab13-7ac5ac4825ee"

# Property ids.
P_RUNTIME_ID, P_CONTROL_TYPE, P_NAME, P_FOCUS = 30000, 30003, 30005, 30008
P_ENABLED, P_AUTOMATION_ID, P_CLASS, P_IS_CONTROL = 30010, 30011, 30012, 30016
P_PASSWORD, P_OFFSCREEN = 30019, 30022
P_HAS_EXPAND, P_HAS_INVOKE, P_HAS_SELECT, P_HAS_TEXT = 30028, 30031, 30036, 30040
P_HAS_TOGGLE, P_HAS_VALUE = 30041, 30043
P_VALUE, P_READONLY, P_EXPAND_STATE, P_SELECTED, P_TOGGLE_STATE = 30045, 30046, 30070, 30079, 30086
P_DEFAULT_ACTION, P_HEADING = 30100, 30173
CACHED_PROPS = (
    P_RUNTIME_ID, P_CONTROL_TYPE, P_NAME, P_FOCUS, P_ENABLED, P_AUTOMATION_ID, P_CLASS, P_IS_CONTROL, P_PASSWORD,
    P_HAS_EXPAND, P_HAS_INVOKE, P_HAS_SELECT, P_HAS_TEXT, P_HAS_TOGGLE, P_HAS_VALUE,
    P_VALUE, P_READONLY, P_EXPAND_STATE, P_SELECTED, P_TOGGLE_STATE, P_DEFAULT_ACTION, P_HEADING,
)

# Pattern ids.
PT_INVOKE, PT_VALUE, PT_EXPAND, PT_SELECT, PT_TEXT = 10000, 10002, 10005, 10010, 10014
PT_TOGGLE, PT_SCROLL_ITEM, PT_LEGACY = 10015, 10017, 10018

TREE_SCOPE_SUBTREE = 7
HEADING_NONE = 80050

E_ELEMENT_NOT_ENABLED = 0x80040200
E_ELEMENT_NOT_AVAILABLE = 0x80040201
E_UIA_TIMEOUT = 0x80131505
RPC_E_CHANGED_MODE = 0x80010106

CONNECTION_TIMEOUT_MS = 1000
TRANSACTION_TIMEOUT_MS = 3000
BROWSER_WARMUP_SEC = 1.5
MAX_LIVE_REFS = 5000
MAX_DOC_CHARS = 4000

# Control type -> role vocabulary shared with AT-SPI. Unlisted types are plain containers.
ROLES = {
    50000: "button", 50002: "check box", 50003: "combo box", 50004: "entry", 50005: "link",
    50006: "image", 50007: "list item", 50011: "menu item", 50013: "radio button", 50015: "slider",
    50016: "spin button", 50019: "page tab", 50020: "static", 50024: "tree item",
    50029: "list item", 50030: "document text", 50031: "button", 50035: "column header",
}
# Scroll bars, thumbs, title bars, separators: decoration, never worth a line.
SKIPPED_TYPES = {50014, 50027, 50037, 50038}
CONTAINER_TYPES = {50032, 50033}
CAPTION_BUTTONS = {"Minimize", "Maximize", "Close", "Minimize-Restore", "Maximize-Restore", "Restore"}

BROWSER_CLASSES = {"Chrome_WidgetWin_1", "MozillaWindowClass"}
TERMINAL_CLASSES = {"TermControl", "ConsoleWindowClass", "PseudoConsoleWindow"}
POPUP_CLASSES = {"#32768", "ComboLBox"}

VT_I4, VT_BSTR, VT_BOOL, VT_I4_ARRAY = 3, 8, 11, 0x2003


class GUID(ctypes.Structure):
    _fields_ = [("data", ctypes.c_ubyte * 16)]

    @classmethod
    def of(cls, text: str) -> GUID:
        return cls.from_buffer_copy(uuid.UUID(text).bytes_le)


class _VariantValue(ctypes.Union):
    # Two pointers wide, like the largest member (BRECORD).
    _fields_ = [
        ("lVal", ctypes.c_int32), ("boolVal", ctypes.c_int16),
        ("ptr", ctypes.c_void_p), ("_size", ctypes.c_void_p * 2),
    ]


class VARIANT(ctypes.Structure):
    _anonymous_ = ("v",)
    _fields_ = [
        ("vt", ctypes.c_uint16), ("r1", ctypes.c_uint16), ("r2", ctypes.c_uint16), ("r3", ctypes.c_uint16),
        ("v", _VariantValue),
    ]


class ComError(RuntimeError):
    def __init__(self, hr: int) -> None:
        self.hr = hr & 0xFFFFFFFF
        super().__init__(f"UI Automation error 0x{self.hr:08X}")


class ComPtr:
    """Owns one COM reference."""

    __slots__ = ("ptr",)

    def __init__(self, ptr: int) -> None:
        self.ptr = ptr

    def call(self, slot: int, argtypes: tuple = (), *args: Any) -> None:
        proto = ctypes.WINFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, *argtypes)
        vtable = ctypes.cast(self.ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        hr = proto(vtable[slot])(self.ptr, *args)
        if hr < 0:
            raise ComError(hr)

    def get(self, slot: int, argtypes: tuple = (), *args: Any) -> ComPtr | None:
        """Call a method whose last parameter returns an interface pointer."""
        out = ctypes.c_void_p()
        self.call(slot, (*argtypes, ctypes.POINTER(ctypes.c_void_p)), *args, ctypes.byref(out))
        return ComPtr(out.value) if out.value else None

    def __del__(self) -> None:
        try:
            if self.ptr:
                self.call(2)
        except Exception:
            pass  # interpreter shutdown, or the owning process is gone
        self.ptr = 0


@dataclass
class UiaNode(Node):
    el: Any = None
    control_type: int = 0
    class_name: str = ""
    automation_id: str = ""
    expandable: bool = False
    has_value: bool = False
    has_text: bool = False
    readonly: bool = False


def node_from_props(p: dict[int, Any], el: Any = None, *, browser: bool = False) -> UiaNode:
    """Translate cached UIA properties into the shared node vocabulary."""
    ctype = p.get(P_CONTROL_TYPE) or 0
    cls = p.get(P_CLASS) or ""
    toggle, select, expand, invoke = (
        bool(p.get(k)) for k in (P_HAS_TOGGLE, P_HAS_SELECT, P_HAS_EXPAND, P_HAS_INVOKE)
    )

    role = ROLES.get(ctype, "panel")
    if cls in TERMINAL_CLASSES and p.get(P_HAS_TEXT):
        role = "terminal"
    elif ctype == 50030 and browser:
        role = "document web"
    elif ctype == 50004 and p.get(P_PASSWORD):
        role = "password text"
    elif ctype == 50000 and toggle:
        role = "toggle button"
    elif (p.get(P_HEADING) or HEADING_NONE) > HEADING_NONE:
        role = "heading"

    # Order is what "click" means for the control: files and rows get selected, not opened.
    if role in ("list item", "radio button", "page tab", "tree item"):
        order = (("select", select), ("toggle", toggle), ("press", invoke), ("open", expand))
    elif role in ("menu item", "combo box"):
        order = (("open", expand), ("press", invoke), ("toggle", toggle), ("select", select))
    else:
        order = (("toggle", toggle), ("press", invoke), ("open", expand), ("select", select))
    actions = [name for name, present in order if present]
    default = (p.get(P_DEFAULT_ACTION) or "").strip()
    if not actions and default:
        # Localized, so node.click_index decides whether it counts as a click.
        actions.append(default)

    states = 1 << SHOWING
    checked = p.get(P_TOGGLE_STATE) == 1
    for bit, on in (
        (SENSITIVE, p.get(P_ENABLED)), (FOCUSED, p.get(P_FOCUS)),
        (PRESSED if role == "toggle button" else CHECKED, toggle and checked),
        (CHECKED if role == "radio button" else SELECTED, select and p.get(P_SELECTED)),
        (EXPANDED, expand and p.get(P_EXPAND_STATE) in (1, 2)),
    ):
        states |= int(bool(on)) << bit

    has_value = bool(p.get(P_HAS_VALUE))
    text = ""
    # A web document's value is its URL, a link's is its target: noise.
    if has_value and role in a11y.TEXT_INPUT_ROLES and role != "password text":
        text = clean_text(p.get(P_VALUE) or "")
    return UiaNode(
        "uia", ".".join(map(str, p.get(P_RUNTIME_ID) or ())), role, clean_text(p.get(P_NAME) or ""), text,
        states, actions, el=el, control_type=ctype, class_name=cls, automation_id=p.get(P_AUTOMATION_ID) or "",
        expandable=expand, has_value=has_value, has_text=bool(p.get(P_HAS_TEXT)), readonly=bool(p.get(P_READONLY)),
    )


def has_content(nodes: list[UiaNode]) -> bool:
    """False for windows that expose only their frame, such as games."""
    return any(
        n.label and n.control_type not in CONTAINER_TYPES
        and not (n.role == "button" and n.automation_id in CAPTION_BUTTONS)
        for n in nodes
    )


def web_ready(nodes: list[UiaNode]) -> bool:
    start = next((i for i, n in enumerate(nodes) if n.role == "document web"), None)
    return start is not None and any(n.label for n in nodes[start + 1:])


class UiaDesktop(BaseDesktop):
    """One client's view of the Windows desktop. Not thread-safe by design."""

    def __init__(self) -> None:
        super().__init__()
        self._uia: ComPtr | None = None
        self._cache: ComPtr | None = None
        self._visible: ComPtr | None = None
        self._warm: set[int] = set()

    # -- transport ---------------------------------------------------------

    def _connect(self) -> None:
        if self._uia is not None:
            return
        if not hasattr(ctypes, "WinDLL"):
            raise A11yUnavailable("UI Automation needs Windows")
        vp, dw, boolean = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32
        # Private DLL handles: prototypes set here must not leak into ctypes.windll users.
        self._user32, self._kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
        self._ole32, self._oleaut32 = ctypes.WinDLL("ole32"), ctypes.WinDLL("oleaut32")
        self._enum_proto = ctypes.WINFUNCTYPE(boolean, vp, vp)
        for dll, name, res, args in (
            (self._user32, "EnumWindows", boolean, (self._enum_proto, vp)),
            (self._user32, "IsWindowVisible", boolean, (vp,)),
            (self._user32, "IsIconic", boolean, (vp,)),
            (self._user32, "GetForegroundWindow", vp, ()),
            (self._user32, "GetWindow", vp, (vp, dw)),
            (self._user32, "GetWindowTextW", ctypes.c_int, (vp, ctypes.c_wchar_p, ctypes.c_int)),
            (self._user32, "GetClassNameW", ctypes.c_int, (vp, ctypes.c_wchar_p, ctypes.c_int)),
            (self._user32, "GetWindowThreadProcessId", dw, (vp, ctypes.POINTER(dw))),
            (self._kernel32, "OpenProcess", vp, (dw, boolean, dw)),
            (self._kernel32, "CloseHandle", boolean, (vp,)),
            (self._kernel32, "QueryFullProcessImageNameW", boolean, (vp, dw, ctypes.c_wchar_p, ctypes.POINTER(dw))),
            (self._ole32, "CoInitializeEx", ctypes.c_int32, (vp, dw)),
            (self._ole32, "CoCreateInstance", ctypes.c_int32, (vp, vp, dw, vp, ctypes.POINTER(vp))),
            (self._oleaut32, "VariantClear", ctypes.c_int32, (vp,)),
            (self._oleaut32, "SysAllocStringLen", vp, (vp, ctypes.c_uint)),
            (self._oleaut32, "SysFreeString", None, (vp,)),
            (self._oleaut32, "SysStringLen", ctypes.c_uint, (vp,)),
            (self._oleaut32, "SafeArrayGetUBound", ctypes.c_int32, (vp, ctypes.c_uint, ctypes.POINTER(ctypes.c_int32))),
            (self._oleaut32, "SafeArrayAccessData", ctypes.c_int32, (vp, ctypes.POINTER(vp))),
            (self._oleaut32, "SafeArrayUnaccessData", ctypes.c_int32, (vp,)),
        ):
            fn = getattr(dll, name)
            fn.restype, fn.argtypes = res, args
        try:
            self._dwmapi = ctypes.WinDLL("dwmapi")
            self._dwmapi.DwmGetWindowAttribute.argtypes = (vp, dw, vp, dw)
        except OSError:
            self._dwmapi = None

        hr = self._ole32.CoInitializeEx(None, 0) & 0xFFFFFFFF  # multithreaded apartment
        if hr >= 0x80000000 and hr != RPC_E_CHANGED_MODE:
            raise A11yUnavailable(f"COM initialization failed: 0x{hr:08X}")
        uia = self._create(CLSID_CUIAutomation8, IID_IUIAutomation2)
        if uia is not None:
            # A hung app must not hold a read for the default 20 seconds.
            for slot, value in ((61, CONNECTION_TIMEOUT_MS), (63, TRANSACTION_TIMEOUT_MS)):
                try:
                    uia.call(slot, (dw,), value)
                except ComError:
                    pass
        else:
            uia = self._create(CLSID_CUIAutomation, IID_IUIAutomation)
        if uia is None:
            raise A11yUnavailable("UI Automation is not available on this system")
        try:
            cache = uia.get(20)
            for prop in CACHED_PROPS:
                try:
                    cache.call(3, (ctypes.c_int32,), prop)
                except ComError:
                    pass  # HeadingLevel does not exist before Windows 10 1803
            self._visible = self._equals(uia, P_OFFSCREEN, False)
        except (ComError, AttributeError) as exc:
            raise A11yUnavailable(f"UI Automation setup failed: {exc}") from exc
        self._cache, self._uia = cache, uia

    def _create(self, clsid: str, iid: str) -> ComPtr | None:
        out = ctypes.c_void_p()
        hr = self._ole32.CoCreateInstance(
            ctypes.byref(GUID.of(clsid)), None, 1, ctypes.byref(GUID.of(iid)), ctypes.byref(out)
        )
        return ComPtr(out.value) if hr >= 0 and out.value else None

    @staticmethod
    def _equals(uia: ComPtr, prop: int, value: bool) -> ComPtr:
        var = VARIANT(vt=VT_BOOL)
        var.boolVal = -1 if value else 0
        cond = uia.get(23, (ctypes.c_int32, VARIANT), prop, var)
        if cond is None:
            raise A11yUnavailable("UI Automation returned no condition")
        return cond

    def _bstr(self, ptr: int | None) -> str:
        """Copy and free a BSTR."""
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr, self._oleaut32.SysStringLen(ptr))
        finally:
            self._oleaut32.SysFreeString(ptr)

    def _prop(self, el: ComPtr, prop: int, *, cached: bool = True) -> Any:
        var = VARIANT()
        try:
            el.call(
                13 if cached else 11, (ctypes.c_int32, ctypes.c_int32, ctypes.POINTER(VARIANT)),
                prop, 0, ctypes.byref(var),
            )
        except ComError:
            return None
        try:
            if var.vt == VT_BSTR:
                return ctypes.wstring_at(var.ptr, self._oleaut32.SysStringLen(var.ptr)) if var.ptr else ""
            if var.vt == VT_BOOL:
                return bool(var.boolVal)
            if var.vt == VT_I4:
                return var.lVal
            if var.vt == VT_I4_ARRAY:
                return self._int_array(var.ptr)
            return None
        finally:
            self._oleaut32.VariantClear(ctypes.byref(var))

    def _int_array(self, array: int) -> tuple[int, ...]:
        upper, data = ctypes.c_int32(-1), ctypes.c_void_p()
        self._oleaut32.SafeArrayGetUBound(array, 1, ctypes.byref(upper))
        if upper.value < 0 or self._oleaut32.SafeArrayAccessData(array, ctypes.byref(data)) < 0:
            return ()
        try:
            return tuple((ctypes.c_int32 * (upper.value + 1)).from_address(data.value))
        finally:
            self._oleaut32.SafeArrayUnaccessData(array)

    # -- reading -----------------------------------------------------------

    def _wstr(self, fn: Any, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(512)
        fn(hwnd, buf, 512)
        return buf.value

    def _pid(self, hwnd: int) -> int:
        pid = ctypes.c_uint32()
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value

    def _process_name(self, pid: int) -> str:
        handle = self._kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            buf, size = ctypes.create_unicode_buffer(1024), ctypes.c_uint32(1024)
            ok = self._kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
            return ntpath.splitext(ntpath.basename(buf.value))[0] if ok else ""
        finally:
            self._kernel32.CloseHandle(handle)

    def _shown(self, hwnd: int) -> bool:
        if not self._user32.IsWindowVisible(hwnd):
            return False
        cloaked = ctypes.c_uint32(0)
        if self._dwmapi is not None:  # suspended store apps, other virtual desktops
            self._dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)
        return not cloaked.value

    def _top_level(self) -> list[int]:
        """Visible top-level windows, topmost first."""
        found: list[int] = []

        def each(hwnd: int, _param: int) -> int:
            if hwnd and self._shown(hwnd):
                found.append(hwnd)
            return 1

        self._user32.EnumWindows(self._enum_proto(each), None)
        return found

    def windows(self) -> list[Window]:
        self._connect()
        front = self._user32.GetForegroundWindow()
        wins = []
        for hwnd in self._top_level():
            title = self._wstr(self._user32.GetWindowTextW, hwnd)
            if title or hwnd == front:
                app = self._process_name(self._pid(hwnd))
                wins.append(Window("uia", str(hwnd), app, title, int(hwnd == front) << ACTIVE))
        return wins

    def _popups(self, main: int) -> list[int]:
        """Open menus and drop-downs are separate top-level windows without a title."""
        pid = self._pid(main)
        return [
            h for h in self._top_level()
            if h != main and self._pid(h) == pid and not self._wstr(self._user32.GetWindowTextW, h)
            and (self._user32.GetWindow(h, 4) == main  # GW_OWNER
                 or self._wstr(self._user32.GetClassNameW, h) in POPUP_CLASSES)
        ]

    def _read(self, hwnd: int, browser: bool) -> list[UiaNode]:
        vp = ctypes.c_void_p
        root = self._uia.get(6, (vp,), hwnd)
        found = root.get(8, (ctypes.c_int32, vp, vp), TREE_SCOPE_SUBTREE, self._visible.ptr, self._cache.ptr) if root else None
        if found is None:
            return []
        count = ctypes.c_int32()
        found.call(3, (ctypes.POINTER(ctypes.c_int32),), ctypes.byref(count))
        nodes = []
        for i in range(min(count.value, a11y.MAX_NODES)):
            el = found.get(4, (ctypes.c_int32,), i)
            if el is None:
                continue
            props = {p: self._prop(el, p) for p in CACHED_PROPS}
            if props[P_IS_CONTROL] is False:
                continue  # layout-only element
            node = node_from_props(props, el, browser=browser)
            if node.control_type in SKIPPED_TYPES:
                continue
            if not node.text and node.has_text and node.role in ("document text", "terminal", "entry"):
                node.text = clean_text(self._visible_text(node))
            nodes.append(node)
        return nodes

    def _visible_text(self, node: UiaNode) -> str:
        try:
            pattern = node.el.get(16, (ctypes.c_int32,), PT_TEXT)
            ranges = pattern.get(6) if pattern else None
            if ranges is None:
                return ""
            count = ctypes.c_int32()
            ranges.call(3, (ctypes.POINTER(ctypes.c_int32),), ctypes.byref(count))
            parts = []
            for i in range(min(count.value, 200)):
                out = ctypes.c_void_p()
                ranges.get(4, (ctypes.c_int32,), i).call(
                    12, (ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)), MAX_DOC_CHARS, ctypes.byref(out)
                )
                parts.append(self._bstr(out.value))
            return "\n".join(parts)[:MAX_DOC_CHARS]
        except (ComError, AttributeError):
            return ""

    def _read_all(self, hwnd: int, browser: bool) -> list[UiaNode]:
        nodes: list[UiaNode] = []
        seen: set[str] = set()
        for i, h in enumerate([hwnd, *self._popups(hwnd)]):
            try:
                part = self._read(h, browser)
            except ComError as exc:
                if i == 0:
                    raise A11yUnavailable(f"The window could not be read: {exc}") from exc
                continue  # the popup closed meanwhile
            for n in part:
                if n.path and n.path in seen:
                    continue
                seen.add(n.path)
                nodes.append(n)
        return nodes

    def snapshot(self, window: str | None = None) -> Snapshot:
        w = self.pick_window(window)
        hwnd = int(w.path)
        browser = self._wstr(self._user32.GetClassNameW, hwnd) in BROWSER_CLASSES
        nodes = self._read_all(hwnd, browser)
        if browser and hwnd not in self._warm:
            # Browsers build the page tree only after the first client asks for it.
            deadline = time.monotonic() + BROWSER_WARMUP_SEC
            size = -1
            while time.monotonic() < deadline and not (web_ready(nodes) and len(nodes) == size):
                size = len(nodes)
                time.sleep(0.08)
                nodes = self._read_all(hwnd, browser)
            self._warm.add(hwnd)
        if not has_content(nodes):
            state = "is minimized" if self._user32.IsIconic(hwnd) else "exposes no readable elements"
            raise A11yUnavailable(f'Window "{w.title or w.app}" {state}.')
        # The frame repeats the title already shown in the header.
        nodes = [n for n in nodes if not (n.control_type in CONTAINER_TYPES and n.name == clean_text(w.title))]
        self._register(nodes)
        return Snapshot(w, nodes, a11y.render(nodes))

    def _register(self, nodes: list[Node]) -> None:
        super()._register(nodes)
        if len(self._by_ref) > MAX_LIVE_REFS:
            # Each node pins an object in the other process; keep the newest.
            current = {n.ref for n in nodes}
            for ref in sorted(self._by_ref)[: len(self._by_ref) - MAX_LIVE_REFS]:
                if ref not in current:
                    del self._by_ref[ref]

    # -- acting ------------------------------------------------------------

    def _pattern(self, node: UiaNode, pattern: int) -> ComPtr | None:
        try:
            return node.el.get(16, (ctypes.c_int32,), pattern)
        except ComError as exc:
            if exc.hr == E_ELEMENT_NOT_AVAILABLE:
                raise ElementNotFound(f"[{node.ref}] {node.label!r} is gone; call see") from exc
            return None

    def click(self, node: UiaNode) -> None:
        idx = node.click_index
        if idx is None:
            raise ElementNotFound(f"[{node.ref}] {node.role} has no click action; use x/y from screen_capture")
        action = node.actions[idx]
        pattern_id, slot = {
            "press": (PT_INVOKE, 3), "toggle": (PT_TOGGLE, 3), "select": (PT_SELECT, 3), "open": (PT_EXPAND, 3),
        }.get(action, (PT_LEGACY, 4))
        if action == "open" and self._prop(node.el, P_EXPAND_STATE, cached=False) in (1, 2):
            slot = 4  # already expanded: a click closes it
        pattern = self._pattern(node, pattern_id)
        if pattern is None:
            raise ElementNotFound(f"[{node.ref}] {node.label!r} no longer supports {action!r}; call see")
        try:
            pattern.call(slot)
        except ComError as exc:
            if exc.hr == E_UIA_TIMEOUT:
                return  # handlers that open a modal dialog do not return until it closes
            if exc.hr == E_ELEMENT_NOT_ENABLED:
                raise ElementNotFound(f"[{node.ref}] {node.label!r} is disabled") from exc
            raise ElementNotFound(f"[{node.ref}] {node.label!r} is gone or refused the click ({exc}); call see") from exc

    def focus(self, node: UiaNode) -> bool:
        try:
            node.el.call(3)
            return True
        except ComError:
            return False

    def set_text(self, node: UiaNode, text: str) -> bool:
        """Replace a field's content directly. False means the caller must use the keyboard."""
        if node.role == "terminal" or not node.has_value or node.readonly:
            return False
        pattern = self._pattern(node, PT_VALUE)
        if pattern is None:
            return False
        units = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16-le")
        bstr = self._oleaut32.SysAllocStringLen(units, len(units) // 2)
        try:
            pattern.call(3, (ctypes.c_void_p,), bstr)
        except ComError:
            return False
        finally:
            self._oleaut32.SysFreeString(bstr)
        if node.role == "password text":
            return True  # never readable back
        want = text.replace("\r\n", "\n").rstrip("\n")
        deadline = time.monotonic() + 0.3
        while True:
            got = (self._prop(node.el, P_VALUE, cached=False) or "").replace("\r\n", "\n").replace("\r", "\n")
            if got.rstrip("\n") == want:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def scroll_to(self, node: UiaNode) -> bool:
        pattern = self._pattern(node, PT_SCROLL_ITEM)
        if pattern is None:
            return False
        try:
            pattern.call(3)
            return True
        except ComError:
            return False
