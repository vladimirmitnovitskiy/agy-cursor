"""Tests for the semantic layer (see/act) against a scripted fake desktop."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_cursor import a11y, semantic
from agy_cursor.a11y import CHECKED, FOCUSED, SENSITIVE, SHOWING, Node, Snapshot, Window


def node(ref: int, role: str, name: str = "", text: str = "", *bits: int, actions: tuple = ("click",)) -> Node:
    states = sum(1 << b for b in (SENSITIVE, SHOWING, *bits))
    return Node("b", f"/{ref}", role, name, text, states, list(actions), ref)


class FakeDesktop(a11y.Desktop):
    """Screens are lists of nodes; `on_click` maps a label to the screens that follow."""

    def __init__(self, screen, on_click=None, active=True, editable=True) -> None:
        super().__init__()
        self.queue = [screen]
        self.on_click = on_click or {}
        self.active = active
        self.editable = editable
        self.log: list[tuple] = []

    def pick_window(self, query=None):
        if self.queue[0] is None:
            raise a11y.ElementNotFound("No window matches")
        return Window("b", "/w", "App", "Title", int(self.active) << a11y.ACTIVE)

    def snapshot(self, window=None):
        w = self.pick_window(window)
        screen = self.queue.pop(0) if len(self.queue) > 1 else self.queue[0]
        self._by_ref.update({n.ref: n for n in screen})
        return Snapshot(w, screen, a11y.render(screen))

    def click(self, n):
        self.log.append(("click", n.label))
        self.queue = list(self.on_click.get(n.label, self.queue))

    def focus(self, n):
        self.log.append(("focus", n.label))
        return True

    def set_text(self, n, text):
        self.log.append(("set", n.label, text))
        return self.editable


def session(desktop):
    sent: list[tuple] = []
    return semantic.SemanticSession(lambda tool, args: sent.append((tool, args)), desktop), sent


class TestRendering(unittest.TestCase):
    def test_lines_show_state_and_drop_repeated_wrappers(self) -> None:
        lines = a11y.render([
            node(1, "heading", "Quiz", actions=()),
            node(2, "label", "", "Yes"),
            node(3, "radio button", "Yes", "", CHECKED),
            node(4, "section", "", "Custom"),
            node(5, "static", "", "Custom", actions=("clickAncestor",)),
            node(6, "password text", "Pin", "1234"),
            node(7, "section", ""),
        ])
        self.assertEqual(lines, [
            "# Quiz", '[3] radio "Yes" (checked)', '[4] clickable "Custom"', '[6] password "Pin" = "***"',
        ])

    def test_find_prefers_exact_enabled_controls(self) -> None:
        off = node(1, "button", "Next")
        off.states &= ~(1 << SENSITIVE)
        nodes = [off, node(2, "button", "Next page"), node(3, "label", "next"), node(4, "button", "Next")]
        self.assertEqual(a11y.find_by_name(nodes, "next").ref, 4)
        self.assertIsNone(a11y.find_by_name(nodes, "next", editable=True))

    def test_diff_counts_duplicates(self) -> None:
        self.assertEqual(a11y.diff_lines(["a", "a", "b"], ["a", "c"]), (["a", "b"], ["c"]))


class TestAct(unittest.TestCase):
    def test_waits_for_next_screen_and_returns_final_view(self) -> None:
        first = [node(1, "button", "Next")]
        second = [node(2, "button", "Finish")]
        done = [node(3, "static", "", "All done", actions=())]
        d = FakeDesktop(first, {"Next": [first, first, second], "Finish": [done]})
        s, _ = session(d)
        text, err, image = s.act({"steps": [
            {"do": "click", "name": "Next"}, {"do": "click", "name": "Finish"}, {"do": "wait_for", "text": "all done"},
        ]})
        self.assertFalse(err, text)
        self.assertFalse(image)
        self.assertEqual(d.log, [("click", "Next"), ("click", "Finish")])
        self.assertIn("All done", text)

    def test_reports_only_changes_after_see(self) -> None:
        rows = [node(i, "button", f"Row {i}") for i in range(10, 40)]
        d = FakeDesktop([node(1, "check box", "Agree"), *rows])
        d.on_click = {"Agree": [[node(1, "check box", "Agree", "", CHECKED), *rows]]}
        s, _ = session(d)
        s.see({})
        text, err, _ = s.act({"steps": [{"do": "click", "ref": 1}]})
        self.assertFalse(err)
        self.assertIn('+ [1] checkbox "Agree" (checked)', text)
        self.assertNotIn("Row 12", text)
        self.assertNotIn("\n- ", text)

    def test_failed_step_stops_the_sequence(self) -> None:
        d = FakeDesktop([node(1, "button", "Pay")])
        s, _ = session(d)
        text, err, _ = s.act({"steps": [
            {"do": "click", "name": "Missing", "timeout_ms": 0}, {"do": "click", "name": "Pay"},
        ]})
        self.assertTrue(err)
        self.assertIn("Step 1 of 2 failed", text)
        self.assertEqual(d.log, [])

    def test_keyboard_fallback_requires_focus(self) -> None:
        field = node(1, "entry", "Email")
        s, sent = session(FakeDesktop([field], active=False, editable=False))
        text, err, _ = s.act({"window": "App", "steps": [{"do": "type", "ref": 1, "text": "x"}]})
        self.assertTrue(err)
        self.assertIn("not focused", text)
        self.assertEqual(sent, [])

        s, sent = session(FakeDesktop([field], editable=False))
        _, err, _ = s.act({"steps": [{"do": "type", "name": "Email", "text": "x", "enter": True}]})
        self.assertFalse(err)
        self.assertEqual(sent, [
            ("keyboard_key", {"combo": "ctrl+a"}), ("keyboard_type", {"text": "x", "press_enter": True}),
        ])

    def test_terminal_uses_terminal_paste_shortcut(self) -> None:
        s, sent = session(FakeDesktop([node(1, "terminal", "zsh", "", FOCUSED)]))
        s.act({"steps": [{"do": "type", "text": "ls", "enter": True}]})
        self.assertEqual(sent, [
            ("keyboard_type", {"text": "ls", "press_enter": True, "paste_shortcut": "ctrl+shift+v"}),
        ])

    def test_closing_the_window_is_success(self) -> None:
        d = FakeDesktop([node(1, "button", "Close")], {"Close": [None]})
        s, _ = session(d)
        text, err, image = s.act({"window": "App", "steps": [{"do": "click", "name": "Close"}]})
        self.assertFalse(err)
        self.assertFalse(image)
        self.assertIn("is closed", text)

    def test_unknown_window_runs_nothing(self) -> None:
        s, sent = session(FakeDesktop(None))
        with self.assertRaises(a11y.ElementNotFound):
            s.act({"window": "Nope", "steps": [{"do": "key", "combo": "Return"}]})
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
