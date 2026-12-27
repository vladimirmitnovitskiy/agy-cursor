---
name: screen-control
description: >-
  Guidelines and best practices for viewing the desktop and controlling the
  mouse cursor, keyboard, and clipboard via the agy-cursor MCP tools (Linux
  Wayland GNOME/KDE portal, wlroots, X11, and Windows 10/11). Use whenever
  asked to see the screen, click UI elements, drag, scroll, or type into
  desktop applications.
---

# Screen Control (`agy-cursor`)

The `agy-cursor` MCP server shares one persistent backend session across both
Antigravity CLI and Antigravity GUI.

- **Wayland (GNOME / KDE Plasma)**: `xdg-desktop-portal` (`RemoteDesktop` +
  `ScreenCast`) + PipeWire (built-in `Gio.DBus` client by default; avoids the
  `libportal 0.11.0` persist bug on `xdg-desktop-portal 1.22+`).
- **Wayland (wlroots: Sway / Hyprland / River / Niri)**: `grim` + `ydotool` /
  `wtype` + `wl-clipboard`.
- **X11**: `xrandr` + `scrot` / `import` / `ffmpeg` + `xdotool` + `xclip` /
  `xsel`.
- **Windows 10/11**: Win32 `ctypes` (`SendInput`, GDI `BitBlt` + cursor draw,
  `PIL.ImageGrab` fallback, Win32 clipboard, per-monitor DPI awareness).

## Fast path (Linux and Windows): `see` and `act`

Each tool call costs you seconds; the work inside it costs milliseconds. Aim for
the fewest calls.

1. `see` once. It returns the focused window as text with numbered controls:
   `[12] button "Save"`, `[7] radio "Yes" (checked)`, `[9] entry "Email" = "a@b"`.
2. `act` with **every step you can already predict**, in one call:
   ```json
   {"steps": [
     {"do": "click", "ref": 7},
     {"do": "type", "name": "Email", "text": "a@b.c"},
     {"do": "click", "name": "Next"},
     {"do": "click", "name": "Confirm"},
     {"do": "wait_for", "text": "Thank you"}
   ]}
   ```
   - Its reply already contains what changed on screen. Do **not** call `see` or
     `screen_capture` afterwards to check.
   - Target by `ref` for something you have seen, by `name` for something that will
     appear later; names are waited for automatically, so skip `wait`.
   - `type` replaces the field's content. Add `"enter": true` to submit.
   - On a failed step, the reply says which one and shows the current screen;
     continue from there instead of repeating the whole sequence.
3. Pass `window` ("Firefox") to work in a window that is not focused. Clicks and
   most text fields work there; `key` steps need focus.
4. Use `screen_capture` only for things that are not text: images, canvas, games,
   layout. Then click with `{"do": "click", "x": .., "y": ..}` inside `act`.
5. On Linux, if `see` says a browser exposes no accessibility tree, tell the user to run
   `agy-cursor a11y on` and restart the browser. Until then use screenshots.
6. On Windows, clicking a list or tree item selects it; follow with
   `{"do": "key", "combo": "Return"}` to open it. Windows running as administrator
   cannot be controlled from a normal process.

The rest of this file covers the pixel path. There the individual tools
(`mouse_click`, `keyboard_key`, ...) correspond to `act` steps (`click`, `key`, ...).

## Pixel workflow

1. **Observe first**: Call `screen_capture` before clicking. Pass `grid=true`
   if targeting small or dense UI elements, or `region={x, y, width, height}` to
   zoom into an area.
2. **Coordinate space**: By default, `mouse_move`, `mouse_click`, `mouse_drag`,
   and `mouse_scroll` use `coord_space="image"`, which maps pixel coordinates
   directly from the most recent `screen_capture` image returned in this
   session (including any resize or region crop). Use `coord_space="logical"`
   for compositor logical coordinates or `coord_space="normalized"` for
   `0..1000`.
3. **Minimize round-trips**:
   - Outside `act`, prefer `batch_actions` whenever executing multiple known steps (e.g.,
     `click` → `type` → `key` → `wait`) — it runs them in one MCP turn and
     returns a single final screenshot.
   - For single steps, set `screenshot_after=true` on `mouse_click`,
     `mouse_drag`, `mouse_scroll`, `keyboard_key`, or `keyboard_type` to inspect
     the result in the same turn.
4. **Layouts & typing**:
   - `keyboard_key` uses Linux evdev keycodes on portal/ydotool backends, so
     hotkeys like `ctrl+c`, `ctrl+v`, `ctrl+shift+t`, `alt+Tab`, and `super`
     work identically on EN and RU keyboard layouts.
   - `keyboard_type` with `method="auto"` uses direct key injection for short
     single-line ASCII and clipboard paste for Cyrillic/Unicode, multiline, or
     long text.
   - If typing ASCII produces Cyrillic because a non-Latin layout is active,
     retry with `method="clipboard"`.
   - When pasting into a terminal emulator, set `paste_shortcut="ctrl+shift+v"`.
   - On Windows, `keyboard_type` sends Unicode directly via `KEYEVENTF_UNICODE`
     (layout-independent for ASCII, Cyrillic, and emoji without modifying the
     clipboard). Note: Windows UIPI blocks `SendInput` into elevated (Admin/UAC)
     windows from a non-elevated process.
5. **First-time permission (portal backend)**: The first `screen_connect` or
   `screen_capture` triggers a desktop sharing dialog where the user selects a
   monitor **and enables remote interaction/control** (on GNOME: the "Allow
   Remote Interaction" switch). If `screen_status` reports missing
   `granted_devices`, call `screen_connect(reset_token=true)` and enable that
   toggle. A persistent `restore_token` is saved and rotated automatically
   only when input permission is granted.
6. **Cleanup**: Call `screen_disconnect` when finished if the user wants to
   stop the screen-sharing indicator.
7. **Troubleshooting**: Ask the user to run `agy-cursor doctor` to check missing
   system dependencies and see exact install commands for their distro.
