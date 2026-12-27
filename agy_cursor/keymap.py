"""Mouse button codes, layout-independent evdev keycodes, and GDK keysym fallback."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Linux evdev button codes from /usr/include/linux/input-event-codes.h
BUTTON_CODES: dict[str, int] = {
    "left": 0x110,        # BTN_LEFT
    "lmb": 0x110,
    "right": 0x111,       # BTN_RIGHT
    "rmb": 0x111,
    "middle": 0x112,      # BTN_MIDDLE
    "mmb": 0x112,
    "side": 0x113,        # BTN_SIDE (standard mouse Back / button 8)
    "back": 0x113,
    "extra": 0x114,       # BTN_EXTRA (standard mouse Forward / button 9)
    "forward": 0x114,
    "btn_forward": 0x115, # BTN_FORWARD
    "btn_back": 0x116,    # BTN_BACK
}

# Linux evdev keycodes from /usr/include/linux/input-event-codes.h.
# Using evdev keycodes for hotkeys and navigation keeps shortcuts working
# identically regardless of active EN/RU keyboard layout.
EVDEV_KEYCODES: dict[str, int] = {
    "esc": 1,
    "escape": 1,
    "1": 2,
    "2": 3,
    "3": 4,
    "4": 5,
    "5": 6,
    "6": 7,
    "7": 8,
    "8": 9,
    "9": 10,
    "0": 11,
    "minus": 12,
    "-": 12,
    "equal": 13,
    "equals": 13,
    "=": 13,
    "backspace": 14,
    "bs": 14,
    "tab": 15,
    "q": 16,
    "w": 17,
    "e": 18,
    "r": 19,
    "t": 20,
    "y": 21,
    "u": 22,
    "i": 23,
    "o": 24,
    "p": 25,
    "leftbrace": 26,
    "bracketleft": 26,
    "[": 26,
    "rightbrace": 27,
    "bracketright": 27,
    "]": 27,
    "enter": 28,
    "return": 28,
    "ret": 28,
    "ctrl": 29,
    "control": 29,
    "lctrl": 29,
    "ctrl_l": 29,
    "control_l": 29,
    "a": 30,
    "s": 31,
    "d": 32,
    "f": 33,
    "g": 34,
    "h": 35,
    "j": 36,
    "k": 37,
    "l": 38,
    "semicolon": 39,
    ";": 39,
    "apostrophe": 40,
    "quote": 40,
    "'": 40,
    "grave": 41,
    "backtick": 41,
    "`": 41,
    "shift": 42,
    "lshift": 42,
    "shift_l": 42,
    "backslash": 43,
    "\\": 43,
    "z": 44,
    "x": 45,
    "c": 46,
    "v": 47,
    "b": 48,
    "n": 49,
    "m": 50,
    "comma": 51,
    ",": 51,
    "dot": 52,
    "period": 52,
    ".": 52,
    "slash": 53,
    "/": 53,
    "rshift": 54,
    "shift_r": 54,
    "kpasterisk": 55,
    "alt": 56,
    "lalt": 56,
    "alt_l": 56,
    "space": 57,
    "spacebar": 57,
    " ": 57,
    "capslock": 58,
    "caps_lock": 58,
    "caps": 58,
    "f1": 59,
    "f2": 60,
    "f3": 61,
    "f4": 62,
    "f5": 63,
    "f6": 64,
    "f7": 65,
    "f8": 66,
    "f9": 67,
    "f10": 68,
    "f11": 87,
    "f12": 88,
    "rctrl": 97,
    "ctrl_r": 97,
    "control_r": 97,
    "sysrq": 99,
    "print": 99,
    "printscreen": 99,
    "prtsc": 99,
    "ralt": 100,
    "alt_r": 100,
    "altgr": 100,
    "home": 102,
    "up": 103,
    "pageup": 104,
    "page_up": 104,
    "pgup": 104,
    "prior": 104,
    "left": 105,
    "right": 106,
    "end": 107,
    "down": 108,
    "pagedown": 109,
    "page_down": 109,
    "pgdn": 109,
    "next": 109,
    "insert": 110,
    "ins": 110,
    "delete": 111,
    "del": 111,
    "super": 125,
    "meta": 125,
    "win": 125,
    "logo": 125,
    "cmd": 125,
    "lsuper": 125,
    "super_l": 125,
    "meta_l": 125,
    "rsuper": 126,
    "super_r": 126,
    "meta_r": 126,
    "compose": 127,
    "menu": 139,
}

# Fallback keysym values for common names (avoids importing GDK when not needed)
COMMON_KEYSYMS: dict[str, int] = {
    "plus": 0x002B,
    "underscore": 0x005F,
    "colon": 0x003A,
    "quotedbl": 0x0022,
    "question": 0x003F,
    "exclam": 0x0021,
    "at": 0x0040,
    "numbersign": 0x0023,
    "dollar": 0x0024,
    "percent": 0x0025,
    "asciicircum": 0x005E,
    "ampersand": 0x0026,
    "asterisk": 0x002A,
    "parenleft": 0x0028,
    "parenright": 0x0029,
    "braceleft": 0x007B,
    "braceright": 0x007D,
    "bar": 0x007C,
    "less": 0x003C,
    "greater": 0x003E,
    "asciitilde": 0x007E,
    "return": 0xFF0D,
    "enter": 0xFF0D,
    "tab": 0xFF09,
    "escape": 0xFF1B,
    "backspace": 0xFF08,
    "delete": 0xFFFF,
    "space": 0x0020,
}

SPECIAL_CHAR_KEYSYMS: dict[str, int] = {
    "\n": 0xFF0D,
    "\r": 0xFF0D,
    "\t": 0xFF09,
    "\b": 0xFF08,
}


@dataclass(frozen=True)
class KeySpec:
    """Represents a key event for libportal session.keyboard_key(is_keysym, code, state)."""

    is_keysym: bool
    code: int
    name: str


def resolve_button(name: str) -> int:
    key = name.strip().lower()
    if key in BUTTON_CODES:
        return BUTTON_CODES[key]
    if key.isdigit():
        return int(key)
    raise ValueError(
        f"Unknown mouse button {name!r}. Valid names: left, right, middle, back, forward"
    )


def _load_gdk() -> Any:
    try:
        import gi
    except Exception:
        return None
    for ver in ("4.0", "3.0"):
        try:
            gi.require_version("Gdk", ver)
            from gi.repository import Gdk

            return Gdk
        except Exception:
            continue
    return None


def _gdk_keyval_from_name(name: str) -> int:
    Gdk = _load_gdk()
    if Gdk is None:
        return 0
    try:
        val = int(Gdk.keyval_from_name(name))
        return 0 if val == 0xFFFFFF else val  # GDK_KEY_VoidSymbol
    except Exception:
        return 0


def _gdk_unicode_to_keyval(ch: str) -> int:
    cp = ord(ch)
    if 0x20 <= cp <= 0x7E:
        return cp
    Gdk = _load_gdk()
    if Gdk is not None:
        try:
            val = int(Gdk.unicode_to_keyval(cp))
            return 0 if val == 0xFFFFFF else val
        except Exception:
            pass
    return 0x01000000 | cp


def resolve_key(name: str, prefer_keysym: bool = False) -> KeySpec:
    """Resolve a key name (e.g. 'ctrl', 'Return', 'a', 'F5') into a KeySpec."""
    raw = name.strip()
    if not raw and name == " ":
        raw = "space"
    if not raw:
        raise ValueError("Key name cannot be empty")
    low = raw.lower()

    if not prefer_keysym and low in EVDEV_KEYCODES:
        return KeySpec(is_keysym=False, code=EVDEV_KEYCODES[low], name=raw)

    if low in COMMON_KEYSYMS:
        return KeySpec(is_keysym=True, code=COMMON_KEYSYMS[low], name=raw)

    if len(raw) == 1:
        ks = _gdk_unicode_to_keyval(raw)
        if ks:
            return KeySpec(is_keysym=True, code=ks, name=raw)

    # Try GDK keyval lookup with original case first, then lowercase
    ks = _gdk_keyval_from_name(raw) or _gdk_keyval_from_name(low)
    if ks:
        return KeySpec(is_keysym=True, code=ks, name=raw)

    if low in EVDEV_KEYCODES:
        return KeySpec(is_keysym=False, code=EVDEV_KEYCODES[low], name=raw)

    raise ValueError(f"Unknown key name: {name!r}")


def parse_combo(combo: str) -> list[KeySpec]:
    """Parse a key or shortcut combo such as 'ctrl+shift+t', 'alt+F4', 'ctrl+plus', or 'Return'."""
    if combo == "+":
        return [resolve_key("plus", prefer_keysym=True)]
    if combo == " ":
        return [resolve_key("space")]

    raw = combo.strip()
    if not raw:
        raise ValueError("Key combo cannot be empty")

    # Handle combos ending with '++' such as 'ctrl++' (meaning ctrl + plus)
    trailing_plus = False
    if raw.endswith("++"):
        raw = raw[:-1]
        trailing_plus = True

    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if trailing_plus:
        parts.append("plus")

    if not parts:
        raise ValueError(f"Invalid key combo: {combo!r}")

    return [resolve_key(part) for part in parts]


def char_to_keyspec(ch: str) -> KeySpec:
    """Resolve a single character for keysym typing."""
    if ch in SPECIAL_CHAR_KEYSYMS:
        return KeySpec(is_keysym=True, code=SPECIAL_CHAR_KEYSYMS[ch], name=repr(ch))
    ks = _gdk_unicode_to_keyval(ch)
    if not ks:
        raise ValueError(f"Cannot map character {ch!r} (U+{ord(ch):04X}) to keysym")
    return KeySpec(is_keysym=True, code=ks, name=ch)


def should_use_clipboard(text: str, method: str = "auto") -> bool:
    """Decide whether to paste via clipboard instead of key-by-key keysym injection."""
    m = method.strip().lower()
    if m == "clipboard":
        return True
    if m == "keysym":
        return False
    if m != "auto":
        raise ValueError(f"Unknown typing method {method!r}. Valid: auto, keysym, clipboard")

    # Non-ASCII (e.g. Cyrillic/emoji), multiline, or long strings are far more reliable
    # via Wayland clipboard paste than keysym synthesis across layouts.
    if len(text) > 40 or "\n" in text or "\r" in text:
        return True
    return any(ord(ch) < 0x20 and ch not in ("\t",) or ord(ch) > 0x7E for ch in text)
