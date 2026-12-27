"""Semantic UI access: read a window as text, act on elements directly.

Shared vocabulary plus the AT-SPI (Linux) implementation; Windows lives in ``uia``.
Talks raw D-Bus to the accessibility bus. Every read is pipelined (all calls for a
tree level are in flight at once), so cost scales with round trips, not node count.
Browsers additionally answer ``Collection.GetMatches`` with only the on-screen nodes.

Needs no portal session, pointer, screenshot, or window focus.
"""

from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable

ROOT = "/org/a11y/atspi/accessible/root"
REGISTRY = "org.a11y.atspi.Registry"
I_ACC = "org.a11y.atspi.Accessible"
I_ACTION = "org.a11y.atspi.Action"
I_TEXT = "org.a11y.atspi.Text"
I_EDIT = "org.a11y.atspi.EditableText"
I_COMP = "org.a11y.atspi.Component"
I_COLL = "org.a11y.atspi.Collection"
I_PROPS = "org.freedesktop.DBus.Properties"

# AtspiStateType bit numbers.
ACTIVE, BUSY, CHECKED, EDITABLE, EXPANDABLE, EXPANDED = 1, 3, 4, 7, 9, 10
FOCUSED, PRESSED, SELECTED, SENSITIVE, SHOWING = 12, 20, 23, 24, 25

CALL_TIMEOUT_MS = 1000
PROBE_TIMEOUT_MS = 250
DEAD_APP_RETRY_SEC = 30.0
MAX_NODES = 3000

WINDOW_ROLES = {"frame", "dialog", "window", "alert", "file chooser", "color chooser"}
TEXT_INPUT_ROLES = {
    "entry", "text", "text box", "password text", "spin button", "search box",
    "document text", "terminal", "editbar", "combo box",
}
INTERACTIVE_ROLES = TEXT_INPUT_ROLES | {
    "button", "push button", "toggle button", "radio button", "check box", "switch",
    "link", "menu", "menu item", "check menu item", "radio menu item", "page tab",
    "list item", "list box option", "option", "tree item", "table cell", "slider",
    "push button menu", "column header", "icon",
}
CLICK_ACTIONS = {"click", "press", "jump", "activate", "select", "check", "uncheck", "open", "toggle"}
NON_CLICK_ACTIONS = {"", "showcontextmenu", "setfocus", "dodefault", "clickancestor", "showmenu"}
SHORT_ROLES = {
    "push button": "button", "toggle button": "toggle", "radio button": "radio",
    "check box": "checkbox", "page tab": "tab", "text box": "entry", "document text": "entry",
    "password text": "password", "push button menu": "menu button", "combo box": "combobox",
}


class A11yUnavailable(RuntimeError):
    """The semantic tree cannot be read here; callers should fall back to pixels."""


class ElementNotFound(RuntimeError):
    pass


@dataclass
class Node:
    bus: str
    path: str
    role: str = ""
    name: str = ""
    text: str = ""
    states: int = 0
    actions: list[str] = field(default_factory=list)
    ref: int = 0

    def has(self, bit: int) -> bool:
        return bool(self.states >> bit & 1)

    @property
    def click_index(self) -> int | None:
        for i, a in enumerate(self.actions):
            if a.lower() in CLICK_ACTIONS:
                return i
        if self.role in INTERACTIVE_ROLES:
            # GTK localizes action names, so accept any action that is not a known non-click.
            for i, a in enumerate(self.actions):
                if a.lower() not in NON_CLICK_ACTIONS:
                    return i
        return None

    @property
    def interactive(self) -> bool:
        if self.role in INTERACTIVE_ROLES:
            return True
        return self.role != "label" and any(a.lower() in ("click", "press", "jump") for a in self.actions)

    @property
    def label(self) -> str:
        return self.name or self.text

    def line(self) -> str:
        if not self.interactive:
            text = self.label
            return f"# {text}" if self.role == "heading" else text
        role = SHORT_ROLES.get(self.role, self.role if self.role in INTERACTIVE_ROLES else "clickable")
        out = f"[{self.ref}] {role}"
        if self.label:
            out += f' "{_clip(self.label, 160)}"'
        if self.role in TEXT_INPUT_ROLES and self.text and self.name:
            value = "*" * 3 if self.role == "password text" else _clip(self.text, 400)
            out += f' = "{value}"'
        flags = [
            word for bit, word in (
                (CHECKED, "checked"), (PRESSED, "pressed"), (SELECTED, "selected"),
                (EXPANDED, "expanded"), (FOCUSED, "focused"),
            ) if self.has(bit)
        ]
        if not self.has(SENSITIVE):
            flags.append("disabled")
        return out + (f" ({', '.join(flags)})" if flags else "")


@dataclass
class Window:
    bus: str
    path: str
    app: str
    title: str
    states: int = 0

    @property
    def active(self) -> bool:
        return bool(self.states >> ACTIVE & 1)


@dataclass
class Snapshot:
    window: Window
    nodes: list[Node]
    lines: list[str]
    busy: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return (self.window.bus, self.window.path)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def clean_text(text: str) -> str:
    """Drop embedded-object placeholders and collapse whitespace."""
    return re.sub(r"\s+", " ", text.replace("\ufffc", " ")).strip()


def render(nodes: list[Node]) -> list[str]:
    """Render nodes in reading order, dropping wrappers that repeat a neighbour's text."""
    lines: list[str] = []
    controls = {n.label for n in nodes if n.interactive and n.label}
    recent: list[str] = []
    for n in nodes:
        if n.interactive:
            # Unnamed containers are pure structure.
            if not n.label and (n.role in ("table cell", "list item", "icon", "menu") or n.role not in INTERACTIVE_ROLES):
                continue
        else:
            text = n.label
            if not text or text in controls or any(text in r for r in recent[-4:]):
                continue
        recent.append(n.label)
        lines.append(n.line())
    return lines


def diff_lines(old: list[str], new: list[str]) -> tuple[list[str], list[str]]:
    """Return (removed, added) keeping order; duplicates are counted, not collapsed."""
    def minus(a: list[str], b: list[str]) -> list[str]:
        budget: dict[str, int] = {}
        for x in b:
            budget[x] = budget.get(x, 0) + 1
        out = []
        for x in a:
            if budget.get(x, 0) > 0:
                budget[x] -= 1
            else:
                out.append(x)
        return out

    return minus(old, new), minus(new, old)


class BaseDesktop:
    """What see/act need from a platform: windows, snapshots, and element actions."""

    def __init__(self) -> None:
        self._refs: dict[tuple[str, str], int] = {}
        self._by_ref: dict[int, Node] = {}

    def windows(self) -> list[Window]:
        raise NotImplementedError

    def snapshot(self, window: str | None = None) -> Snapshot:
        raise NotImplementedError

    def click(self, node: Node) -> None:
        raise NotImplementedError

    def focus(self, node: Node) -> bool:
        raise NotImplementedError

    def set_text(self, node: Node, text: str) -> bool:
        raise NotImplementedError

    def scroll_to(self, node: Node) -> bool:
        raise NotImplementedError

    def pick_window(self, query: str | None = None) -> Window:
        wins = self.windows()
        if query:
            q = query.casefold()
            hits = [w for w in wins if q in w.title.casefold() or q in w.app.casefold()]
            if not hits:
                raise ElementNotFound(f"No window matches {query!r}. Open: {describe_windows(wins)}")
            return next((w for w in hits if w.active), hits[0])
        # A modal dialog and its parent can both claim ACTIVE; the later child is on top.
        active = [w for w in wins if w.active and w.app != "gnome-shell"]
        if not active:
            raise A11yUnavailable(
                "The focused window exposes no accessibility tree. "
                f"Readable windows: {describe_windows(wins) or 'none'}"
            )
        return active[-1]

    def _register(self, nodes: list[Node]) -> None:
        """Give every element a number that stays the same between reads."""
        for n in nodes:
            n.ref = self._refs.setdefault((n.bus, n.path), len(self._refs) + 1)
            self._by_ref[n.ref] = n

    def resolve(self, snap: Snapshot | None, ref: int | None, name: str | None, *, editable: bool = False) -> Node:
        if ref is not None:
            node = self._by_ref.get(int(ref))
            if node is None:
                raise ElementNotFound(f"Unknown element [{ref}]; call see for current numbers")
            return node
        node = find_by_name(snap.nodes if snap else [], name or "", editable=editable)
        if node is None:
            raise ElementNotFound(f"No visible element named {name!r}")
        return node


class Desktop(BaseDesktop):
    """One client's view of the accessibility bus. Not thread-safe by design."""

    def __init__(self) -> None:
        super().__init__()
        self._conn: Any = None
        self._ctx: Any = None
        self._GLib: Any = None
        self._dead: dict[str, float] = {}
        self._alive: set[str] = set()

    # -- transport ---------------------------------------------------------

    def _connect(self) -> None:
        if self._conn is not None and not self._conn.is_closed():
            return
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib
        except (ImportError, ValueError) as exc:
            raise A11yUnavailable(f"PyGObject is not available: {exc}") from exc
        self._GLib = GLib
        self._ctx = self._ctx or GLib.MainContext.new()
        try:
            session = Gio.bus_get_sync(Gio.BusType.SESSION)
            addr = session.call_sync(
                "org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress",
                None, None, Gio.DBusCallFlags.NONE, 2000, None,
            ).unpack()[0]
            flags = Gio.DBusConnectionFlags
            self._conn = Gio.DBusConnection.new_for_address_sync(
                addr, flags.AUTHENTICATION_CLIENT | flags.MESSAGE_BUS_CONNECTION, None, None
            )
        except GLib.Error as exc:
            raise A11yUnavailable(f"Accessibility bus is unreachable: {exc.message}") from exc
        # Bus names are per-connection: old refs can never resolve again.
        self._refs.clear()
        self._by_ref.clear()
        self._dead.clear()
        self._alive.clear()

    def _run(self, start: Callable[[Callable[..., None]], None], timeout_ms: int = CALL_TIMEOUT_MS) -> None:
        """Run a batch of pipelined calls; callbacks may issue further calls."""
        self._connect()
        pending = [0]
        ctx = self._ctx

        def call(bus: str, path: str, iface: str, method: str, args: Any, cb: Callable[[Any], None],
                 timeout_ms: int = timeout_ms) -> None:
            pending[0] += 1

            def done(conn: Any, res: Any) -> None:
                try:
                    value = conn.call_finish(res).unpack()
                except self._GLib.Error:
                    value = None
                pending[0] -= 1
                cb(value)

            self._conn.call(bus, path, iface, method, args, None, 0, timeout_ms, None, done)

        ctx.push_thread_default()
        try:
            start(call)
            while pending[0]:
                ctx.iteration(True)
        finally:
            ctx.pop_thread_default()

    def _call(self, node: Any, iface: str, method: str, args: Any = None, timeout_ms: int = CALL_TIMEOUT_MS) -> Any:
        box: list[Any] = [None]
        self._run(
            lambda call: call(node.bus, node.path, iface, method, args, lambda v: box.__setitem__(0, v)),
            timeout_ms,
        )
        return box[0]

    # -- reading -----------------------------------------------------------

    def windows(self) -> list[Window]:
        found: list[Window] = []
        now = time.monotonic()
        apps: list[str] = []
        self._run(lambda call: call(
            REGISTRY, ROOT, I_ACC, "GetChildren", None,
            lambda v: apps.extend(b for b, _ in (v[0] if v else [])),
        ))
        apps = [b for b in apps if now - self._dead.get(b, -1e9) > DEAD_APP_RETRY_SEC]
        V = self._GLib.Variant
        name_arg = V("(ss)", (I_ACC, "Name"))
        names: dict[str, str] = {}

        def start(call: Callable[..., None]) -> None:
            for bus in apps:
                def on_name(v: Any, bus: str = bus) -> None:
                    names[bus] = v[0] if v else ""

                def on_children(v: Any, bus: str = bus) -> None:
                    if v is None:
                        # A hung app would otherwise cost a full timeout on every read.
                        # One that has answered before is merely busy: keep asking it.
                        if bus not in self._alive:
                            self._dead[bus] = now
                        return
                    self._alive.add(bus)
                    for cb_bus, path in v[0]:
                        w = Window(cb_bus, path, "", "")
                        found.append(w)
                        call(cb_bus, path, I_PROPS, "Get", name_arg,
                             lambda x, w=w: setattr(w, "title", x[0] if x else ""))
                        call(cb_bus, path, I_ACC, "GetState", None,
                             lambda x, w=w: setattr(w, "states", _bits(x)))

                limit = CALL_TIMEOUT_MS if bus in self._alive else PROBE_TIMEOUT_MS
                call(bus, ROOT, I_PROPS, "Get", name_arg, on_name, limit)
                call(bus, ROOT, I_ACC, "GetChildren", None, on_children, limit)

        self._run(start)
        for w in found:
            w.app = names.get(w.bus, "")
        return found

    def _visible_paths(self, w: Window) -> list[tuple[str, str]]:
        """On-screen descendants in reading order."""
        V = self._GLib.Variant
        # MatchRule: states ALL {SHOWING}; attributes/roles/interfaces unconstrained.
        rule = ([1 << SHOWING, 0], 1, {}, 1, [], 1, [], 1, False)
        got = self._call(
            w, I_COLL, "GetMatches", V("((aiia{ss}iaiiasib)uib)", (rule, 1, MAX_NODES, True))
        )
        if got and got[0]:
            return [tuple(x) for x in got[0]]

        # GTK4/Qt: no Collection. Walk, pruning anything that is not showing.
        kids: dict[tuple[str, str], list[tuple[str, str]]] = {}
        showing: set[tuple[str, str]] = set()
        root = (w.bus, w.path)

        def start(call: Callable[..., None]) -> None:
            def expand(key: tuple[str, str]) -> None:
                call(*key, I_ACC, "GetChildren", None, lambda v: on_children(key, v))

            def on_children(key: tuple[str, str], v: Any) -> None:
                fresh = [tuple(c) for c in (v[0] if v else []) if tuple(c) not in kids]
                kids[key] = fresh
                for c in fresh[:400]:
                    if len(kids) >= MAX_NODES:
                        break
                    kids[c] = []
                    call(*c, I_ACC, "GetState", None, lambda s, c=c: on_state(c, s))

            def on_state(key: tuple[str, str], s: Any) -> None:
                if _bits(s) >> SHOWING & 1:
                    showing.add(key)
                    expand(key)

            expand(root)

        self._run(start)
        order: list[tuple[str, str]] = []
        stack = [root]
        while stack:
            key = stack.pop()
            if key in showing:
                order.append(key)
            stack.extend(reversed(kids.get(key, [])))
        return order

    def snapshot(self, window: str | None = None) -> Snapshot:
        w = self.pick_window(window)
        self._connect()
        nodes = [Node(b, p) for b, p in self._visible_paths(w)]
        V = self._GLib.Variant
        name_arg = V("(ss)", (I_ACC, "Name"))
        count_arg = V("(ss)", (I_ACTION, "NActions"))
        text_arg = V("(ii)", (0, -1))

        def start(call: Callable[..., None]) -> None:
            for n in nodes:
                def on_count(v: Any, n: Node = n) -> None:
                    total = min(v[0], 4) if v and isinstance(v[0], int) else 0
                    n.actions = [""] * total
                    for i in range(total):
                        call(n.bus, n.path, I_ACTION, "GetName", V("(i)", (i,)),
                             lambda x, n=n, i=i: n.actions.__setitem__(i, x[0] if x else ""))

                call(n.bus, n.path, I_ACC, "GetRoleName", None,
                     lambda v, n=n: setattr(n, "role", v[0] if v else ""))
                call(n.bus, n.path, I_ACC, "GetState", None,
                     lambda v, n=n: setattr(n, "states", _bits(v)))
                call(n.bus, n.path, I_PROPS, "Get", name_arg,
                     lambda v, n=n: setattr(n, "name", clean_text(v[0]) if v else ""))
                call(n.bus, n.path, I_TEXT, "GetText", text_arg,
                     lambda v, n=n: setattr(n, "text", clean_text(v[0]) if v else ""))
                call(n.bus, n.path, I_PROPS, "Get", count_arg, on_count)

        self._run(start)
        self._register(nodes)
        busy = any(n.role.startswith("document") and n.has(BUSY) for n in nodes)
        return Snapshot(w, nodes, render(nodes), busy)

    # -- acting ------------------------------------------------------------

    def click(self, node: Node) -> None:
        idx = node.click_index
        if idx is None:
            raise ElementNotFound(
                f"[{node.ref}] {node.role} has no click action; use x/y from screen_capture"
            )
        # Menus and modal dialogs may not reply until closed, so a timeout is not a failure;
        # an explicit False or a vanished element is.
        res = self._call(node, I_ACTION, "DoAction", self._GLib.Variant("(i)", (idx,)))
        if (res is None and self._call(node, I_ACC, "GetRoleName", None, PROBE_TIMEOUT_MS) is None) or (
            res is not None and not res[0]
        ):
            raise ElementNotFound(f"[{node.ref}] {node.label!r} is gone or refused the click; call see")

    def focus(self, node: Node) -> bool:
        res = self._call(node, I_COMP, "GrabFocus")
        return bool(res and res[0])

    def set_text(self, node: Node, text: str) -> bool:
        """Replace a field's content directly. False means the caller must use the keyboard."""
        # Firefox corrupts non-BMP text (emoji) set this way, so never touch the field with it.
        if node.role == "terminal" or any(ord(c) > 0xFFFF for c in text):
            return False
        res = self._call(node, I_EDIT, "SetTextContents", self._GLib.Variant("(s)", (text,)))
        if not (res and res[0]):
            return False
        # Browsers apply the change in another process, so the new value shows up a bit later.
        deadline = time.monotonic() + 0.3
        while True:
            got = self._call(node, I_TEXT, "GetText", self._GLib.Variant("(ii)", (0, -1)))
            if got is None:
                return False
            # Password fields read back masked, so compare length there.
            if got[0] == text or (node.role == "password text" and len(got[0]) == len(text)):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def scroll_to(self, node: Node) -> bool:
        res = self._call(node, I_COMP, "ScrollTo", self._GLib.Variant("(u)", (6,)))
        return bool(res and res[0])


def open_desktop() -> BaseDesktop:
    if sys.platform == "win32":
        from .uia import UiaDesktop

        return UiaDesktop()
    return Desktop()


def _bits(v: Any) -> int:
    if not v or not v[0]:
        return 0
    words = v[0]
    return (words[0] & 0xFFFFFFFF) | ((words[1] & 0xFFFFFFFF) << 32 if len(words) > 1 else 0)


def describe_windows(wins: list[Window]) -> str:
    return ", ".join(f'"{w.title or w.app}" ({w.app})' for w in wins if w.app != "gnome-shell" and (w.title or w.app))


def find_by_name(nodes: list[Node], name: str, *, editable: bool = False) -> Node | None:
    """Best match by label: exact beats prefix beats substring; enabled controls only."""
    q = clean_text(name).casefold()
    if not q:
        return None
    best: tuple[int, int, Node] | None = None
    for i, n in enumerate(nodes):
        if editable:
            if n.role not in TEXT_INPUT_ROLES:
                continue
        elif n.click_index is None:
            continue
        if not n.has(SENSITIVE):
            continue
        label = n.label.casefold()
        rank = 0 if label == q else 1 if label.startswith(q) else 2 if q in label else 9
        # Prefer real controls over labels and clickable wrappers of the same name.
        rank = rank * 2 + (0 if n.role in INTERACTIVE_ROLES else 1)
        if rank < 18 and (best is None or (rank, i) < best[:2]):
            best = (rank, i, n)
    return best[2] if best else None
