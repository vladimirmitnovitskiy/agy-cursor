"""`see` / `act`: run a whole UI flow per model turn and answer with text, not pictures.

The model turn (seconds) dwarfs any local work (milliseconds), so this layer spends local
time freely -- waiting for elements, letting the UI settle, diffing -- to save turns.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from . import a11y

POLL_SEC = 0.04
QUIET_SEC = 0.35  # give up waiting for a reaction after this long without any change
SETTLE_MAX_SEC = 2.5
FIND_TIMEOUT_MS = 3000
MAX_LINES = 150
MAX_STEPS = 50

# Sends a legacy pointer/keyboard tool call; raises on failure.
SendInput = Callable[[str, dict[str, Any]], None]

INPUT_TOOLS = {
    "move": "mouse_move", "click": "mouse_click", "button": "mouse_button",
    "drag": "mouse_drag", "scroll": "mouse_scroll", "key": "keyboard_key", "type": "keyboard_type",
}


class StepError(RuntimeError):
    pass


def view_lines(snap: a11y.Snapshot, toolbar: bool = False) -> list[str]:
    """Lines to show. Browser toolbars are folded: they are noise on nearly every turn."""
    start = next((i for i, n in enumerate(snap.nodes) if n.role == "document web"), None)
    if toolbar or start is None:
        return snap.lines
    chrome = [n for n in snap.nodes[:start] if n.interactive and n.label]
    kept = [n for n in chrome if n.role in a11y.TEXT_INPUT_ROLES or n.role == "page tab"]
    lines = [n.line() for n in kept]
    hidden = len(chrome) - len(kept)
    if hidden:
        lines.append(f"({hidden} browser toolbar controls hidden; still clickable by name)")
    return lines + a11y.render(snap.nodes[start:])


def format_view(snap: a11y.Snapshot, *, find: str | None = None, toolbar: bool = False,
                max_lines: int = MAX_LINES) -> str:
    head = f'Window "{snap.window.title}" ({snap.window.app})'
    if not snap.window.active:
        head += " -- not focused: element clicks work, keyboard steps do not"
    lines = view_lines(snap, toolbar)
    if find:
        q = find.casefold()
        lines = [x for x in snap.lines if q in x.casefold()] or [f"(nothing visible matches {find!r})"]
    extra = len(lines) - max_lines
    if extra > 0:
        lines = lines[:max_lines] + [f"(+{extra} more lines; narrow with find or raise max_lines)"]
    if not lines:
        lines = ["(no readable elements; use screen_capture)"]
    return "\n".join([head, *lines])


def format_change(old: a11y.Snapshot | None, new: a11y.Snapshot) -> str:
    """Only what changed, or the full view when that is shorter or the window differs."""
    if old is None or old.key != new.key:
        return format_view(new)
    before, after = view_lines(old), view_lines(new)
    removed, added = a11y.diff_lines(before, after)
    if not removed and not added:
        return "No visible change."
    if len(added) + len(removed) > max(12, len(after) * 0.6):
        return format_view(new)
    out = [f'Changes in "{new.window.title}" (other elements keep their numbers):']
    out += [f"+ {x}" for x in added]
    # A control's new line already supersedes its old one.
    updated = {x.split("]")[0] for x in added if x.startswith("[")}
    out += [f"- {x}" for x in removed if x.split("]")[0] not in updated]
    return "\n".join(out)


class SemanticSession:
    def __init__(self, send: SendInput, desktop: a11y.BaseDesktop | None = None) -> None:
        self.desktop = desktop or a11y.open_desktop()
        self._send = send
        self.last: a11y.Snapshot | None = None

    # -- public ------------------------------------------------------------

    def see(self, args: dict[str, Any]) -> str:
        self.last = self.desktop.snapshot(args.get("window"))
        return format_view(
            self.last, find=args.get("find"), toolbar=bool(args.get("toolbar", False)),
            max_lines=int(args.get("max_lines", MAX_LINES)),
        )

    def act(self, args: dict[str, Any]) -> tuple[str, bool, bool]:
        """Run steps. Returns (text, had_error, need_image)."""
        steps = args.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError("act requires a non-empty 'steps' list")
        if len(steps) > MAX_STEPS:
            raise ValueError(f"act accepts at most {MAX_STEPS} steps")
        window = args.get("window")
        shown = self.last
        # A mistyped window must fail loudly before any step runs.
        snap = self.desktop.snapshot(window) if window else self._try_snapshot(None)
        # What the model last saw is the diff base; without one it needs the full view.
        base = shown if shown is not None and snap is not None and shown.key == snap.key else None

        error = None
        dirty = False
        for i, step in enumerate(steps, 1):
            try:
                if not isinstance(step, dict) or not step.get("do"):
                    raise StepError("each step needs a 'do' field")
                if dirty and self._needs_fresh_view(step):
                    snap = self._settle(window, snap)
                    dirty = False
                snap, changed = self._step(step, snap, window)
                dirty = dirty or changed
            except Exception as exc:
                error = f"Step {i} of {len(steps)} failed: {exc}. Steps before it were done, later ones were not."
                break

        if dirty:
            snap = self._settle(window, snap)
        elif snap is not None:
            snap = self._try_snapshot(window) or snap
        status = error or f"Done: {len(steps)} step{'s' if len(steps) > 1 else ''}."
        if snap is None and window:
            # Closing the window is a normal outcome of a click, not a failure.
            status += f" Window {window!r} is closed."
            snap = self._try_snapshot(None)
            if snap is None:
                self.last = None
                return (status, error is not None, False)
        self.last = snap
        if snap is None:
            return (status, error is not None, True)
        return (f"{status}\n{format_change(base, snap)}", error is not None, False)

    # -- steps -------------------------------------------------------------

    @staticmethod
    def _needs_fresh_view(step: dict[str, Any]) -> bool:
        # Name lookups right after an action could match the outgoing screen.
        return bool(step.get("name")) or step.get("do") == "wait_for"

    def _step(self, step: dict[str, Any], snap: a11y.Snapshot | None, window: str | None,
              ) -> tuple[a11y.Snapshot | None, bool]:
        do = str(step["do"]).strip().lower()
        if do == "wait":
            time.sleep(max(0, min(10000, int(step.get("ms", 100)))) / 1000.0)
            return (snap, True)
        if do == "wait_for":
            return (self._wait_for(step, window), False)
        if do not in INPUT_TOOLS:
            raise StepError(f"unknown step {do!r}; use click, type, key, scroll, wait_for, wait, move, drag, button")

        if step.get("ref") is not None or step.get("name"):
            if do not in ("click", "type", "scroll"):
                raise StepError(f"{do!r} does not take ref/name")
            node, snap = self._locate(step, snap, window, editable=do == "type")
            if do == "click":
                self.desktop.click(node)
            elif do == "scroll":
                if not self.desktop.scroll_to(node):
                    raise StepError(f"[{node.ref}] cannot be scrolled into view")
            else:
                self._type_into(node, step, window)
            return (snap, True)

        params = {k: v for k, v in step.items() if k not in ("do", "ref", "name", "enter", "screenshot_after")}
        if do in ("type", "key") and window:
            self._require_focus(window)
        if do == "type":
            if "text" not in step:
                raise StepError("type needs 'text'")
            params["press_enter"] = bool(step.get("enter", step.get("press_enter", False)))
            focused = next((n for n in snap.nodes if n.has(a11y.FOCUSED)), None) if snap else None
            if focused is not None and focused.role == "terminal":
                params.setdefault("paste_shortcut", "ctrl+shift+v")
        self._send(INPUT_TOOLS[do], params)
        return (snap, True)

    def _type_into(self, node: a11y.Node, step: dict[str, Any], window: str | None) -> None:
        if "text" not in step:
            raise StepError("type needs 'text'")
        text = str(step["text"])
        enter = bool(step.get("enter", False))
        direct = self.desktop.set_text(node, text)
        if direct and not enter:
            return
        # Keystrokes land in whatever window has focus, so never send them blind.
        self._require_focus(window)
        if not self.desktop.focus(node):
            raise StepError(f"[{node.ref}] did not accept focus")
        if direct:
            self._send("keyboard_key", {"combo": "Return"})
            return
        params: dict[str, Any] = {"text": text, "press_enter": enter}
        if node.role == "terminal":
            params["paste_shortcut"] = "ctrl+shift+v"
        else:
            self._send("keyboard_key", {"combo": "ctrl+a"})
        self._send("keyboard_type", params)

    def _require_focus(self, window: str | None) -> None:
        if window and not self.desktop.pick_window(window).active:
            raise StepError(f"window {window!r} is not focused, so keyboard input would go elsewhere")

    def _locate(self, step: dict[str, Any], snap: a11y.Snapshot | None, window: str | None, *,
                editable: bool) -> tuple[a11y.Node, a11y.Snapshot | None]:
        ref, name = step.get("ref"), step.get("name")
        if snap is None and ref is None:
            raise StepError("this window exposes no named elements; use x/y from the screenshot")
        deadline = time.monotonic() + int(step.get("timeout_ms", FIND_TIMEOUT_MS)) / 1000.0
        while True:
            try:
                return (self.desktop.resolve(snap, ref, name, editable=editable), snap)
            except a11y.ElementNotFound:
                if ref is not None or time.monotonic() >= deadline:
                    raise
            time.sleep(POLL_SEC)
            snap = self._try_snapshot(window) or snap

    def _wait_for(self, step: dict[str, Any], window: str | None) -> a11y.Snapshot:
        text = str(step.get("text") or step.get("name") or "").strip()
        if not text:
            raise StepError("wait_for needs 'text'")
        gone = bool(step.get("gone", False))
        timeout_ms = max(0, min(30000, int(step.get("timeout_ms", 10000))))
        deadline = time.monotonic() + timeout_ms / 1000.0
        q = text.casefold()
        while True:
            snap = self.desktop.snapshot(window)
            if any(q in x.casefold() for x in snap.lines) != gone:
                return snap
            if time.monotonic() >= deadline:
                raise StepError(f"{text!r} {'still visible' if gone else 'did not appear'} after {timeout_ms} ms")
            time.sleep(POLL_SEC)

    # -- settling ----------------------------------------------------------

    def _try_snapshot(self, window: str | None) -> a11y.Snapshot | None:
        try:
            return self.desktop.snapshot(window)
        except (a11y.A11yUnavailable, a11y.ElementNotFound):
            return None

    def _settle(self, window: str | None, before: a11y.Snapshot | None) -> a11y.Snapshot | None:
        """Wait until the UI has reacted and stopped changing (or clearly will not react)."""
        start = time.monotonic()
        prev: a11y.Snapshot | None = None
        while True:
            cur = self._try_snapshot(window)
            now = time.monotonic() - start
            same = cur is not None and prev is not None and cur.key == prev.key and cur.lines == prev.lines
            reacted = cur is not None and (before is None or cur.key != before.key or cur.lines != before.lines)
            if same and not cur.busy and (reacted or now >= QUIET_SEC):
                return cur
            if now >= (SETTLE_MAX_SEC if cur is not None else QUIET_SEC):
                return cur
            prev = cur
            time.sleep(POLL_SEC)
