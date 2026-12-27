"""Platform-independent tests for the Windows semantic backend. Live: tests/windows_live.py."""

from __future__ import annotations

import ctypes
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agy_cursor import a11y, mcp_server, uia


def make(ctype: int, name: str = "", **props) -> uia.UiaNode:
    ids = {k: getattr(uia, f"P_{k.upper()}") for k in props}
    raw = {uia.P_CONTROL_TYPE: ctype, uia.P_NAME: name, uia.P_ENABLED: True}
    raw.update({ids[k]: v for k, v in props.items()})
    return uia.node_from_props(raw)


class FakePattern:
    def __init__(self, log: list, pattern: int, hr: int = 0) -> None:
        self.log, self.pattern, self.hr = log, pattern, hr

    def call(self, slot: int, *_args) -> None:
        self.log.append((self.pattern, slot))
        if self.hr:
            raise uia.ComError(self.hr)


class FakeElement:
    def __init__(self, hr: int = 0) -> None:
        self.log: list = []
        self.hr = hr

    def get(self, slot: int, _types: tuple, pattern: int) -> FakePattern:
        assert slot == 16
        return FakePattern(self.log, pattern, self.hr)


class TestNodes(unittest.TestCase):
    def test_abi_sizes(self) -> None:
        self.assertEqual(ctypes.sizeof(uia.GUID), 16)
        self.assertEqual(ctypes.sizeof(uia.VARIANT), 8 + 2 * ctypes.sizeof(ctypes.c_void_p))
        self.assertEqual(uia.VARIANT.ptr.offset, 8)
        self.assertEqual(bytes(uia.GUID.of(uia.IID_IUIAutomation).data[:4]), bytes([0x7D, 0xE5, 0xCB, 0x30]))

    def test_roles_states_and_lines(self) -> None:
        nodes = [
            make(50020, "Settings", heading=80051),
            make(50013, "Red", has_select=True, selected=True),
            make(50002, "Agree", has_toggle=True, toggle_state=1),
            make(50000, "Bold", has_toggle=True, toggle_state=1),
            make(50004, "Email", has_value=True, value="a@b"),
            make(50004, "Pin", has_value=True, value="1234", password=True),
            make(50003, "Size", has_expand=True, expand_state=1),
            make(50000, "Send", has_invoke=True, enabled=False),
            make(50005, "Docs", has_invoke=True, has_value=True, value="https://example.com"),
        ]
        for i, n in enumerate(nodes, 1):
            n.ref = i
        self.assertEqual(a11y.render(nodes), [
            "# Settings", '[2] radio "Red" (checked)', '[3] checkbox "Agree" (checked)',
            '[4] toggle "Bold" (pressed)', '[5] entry "Email" = "a@b"', '[6] password "Pin"',
            '[7] combobox "Size" (expanded)', '[8] button "Send" (disabled)', '[9] link "Docs"',
        ])

    def test_click_means_select_for_rows_and_ignores_container_default_actions(self) -> None:
        row = make(50007, "report.pdf", has_select=True, has_invoke=True)
        self.assertEqual(row.actions[row.click_index], "select")
        self.assertIsNone(make(50020, "text", default_action="clickAncestor").click_index)
        div = make(50026, "Card", default_action="click")
        self.assertTrue(div.interactive)

    def test_frame_only_windows_have_no_content(self) -> None:
        frame = [make(50032, "Game"), make(50000, "Close", has_invoke=True, automation_id="Close")]
        self.assertFalse(uia.has_content(frame))
        self.assertTrue(uia.has_content([*frame, make(50000, "Play", has_invoke=True)]))


class TestActions(unittest.TestCase):
    def click(self, hr: int = 0, state: int = 0, **props) -> list:
        node = make(props.pop("ctype", 50000), "X", **props)
        node.el = FakeElement(hr)
        with mock.patch.object(uia.UiaDesktop, "_prop", return_value=state):
            uia.UiaDesktop().click(node)
        return node.el.log

    def test_click_uses_the_matching_pattern(self) -> None:
        self.assertEqual(self.click(has_invoke=True), [(uia.PT_INVOKE, 3)])
        self.assertEqual(self.click(ctype=50002, has_toggle=True), [(uia.PT_TOGGLE, 3)])
        self.assertEqual(self.click(ctype=50007, has_select=True), [(uia.PT_SELECT, 3)])
        self.assertEqual(self.click(ctype=50003, has_expand=True), [(uia.PT_EXPAND, 3)])
        self.assertEqual(self.click(ctype=50003, has_expand=True, state=1), [(uia.PT_EXPAND, 4)])
        self.assertEqual(self.click(default_action="Press"), [(uia.PT_LEGACY, 4)])

    def test_modal_timeout_is_success_but_a_lost_element_is_not(self) -> None:
        self.assertEqual(self.click(hr=uia.E_UIA_TIMEOUT, has_invoke=True), [(uia.PT_INVOKE, 3)])
        for hr in (uia.E_ELEMENT_NOT_AVAILABLE, uia.E_ELEMENT_NOT_ENABLED):
            with self.assertRaises(a11y.ElementNotFound):
                self.click(hr=hr, has_invoke=True)

    def test_refs_are_stable_and_bounded(self) -> None:
        d = uia.UiaDesktop()
        first = a11y.Node("uia", "1.2")
        d._register([first])
        with mock.patch.object(uia, "MAX_LIVE_REFS", 3):
            d._register([a11y.Node("uia", f"9.{i}") for i in range(5)])
            again = a11y.Node("uia", "1.2")
            d._register([again])
        self.assertEqual(again.ref, first.ref)
        self.assertLessEqual(len(d._by_ref), 4)


class TestSelection(unittest.TestCase):
    def test_platform_picks_backend_and_tools(self) -> None:
        with mock.patch.object(sys, "platform", "win32"):
            self.assertIsInstance(a11y.open_desktop(), uia.UiaDesktop)
            names = {t["name"] for t in mcp_server.listed_tools()}
        self.assertLessEqual({"see", "act", "screen_capture"}, names)
        self.assertNotIn("mouse_click", names)

    @unittest.skipIf(sys.platform == "win32", "needs a system without UI Automation")
    def test_unavailable_elsewhere(self) -> None:
        with self.assertRaises(a11y.A11yUnavailable):
            uia.UiaDesktop().snapshot()


if __name__ == "__main__":
    unittest.main()
