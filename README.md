# agy-cursor

Desktop screen viewing and cursor, keyboard, and clipboard control for **Google Antigravity** (both **CLI `agy`** and **GUI App/IDE**), plus a standalone CLI.

Works across **Linux (Wayland GNOME/KDE portal, wlroots, X11)** and **Windows 10/11** with a single shared background daemon so CLI and GUI share the same session without duplicate permission prompts.

---

## Why it is fast

A model turn takes seconds; a click takes milliseconds. In a real 469-call session the
screenshot loop spent three turns per action, because Antigravity saves MCP images to disk
and the model has to open the file: `click` → `screen_capture` → `read_file`.

The default tools avoid that loop:

- **`see`** reads a window as text through the accessibility tree (AT-SPI on Linux, UI Automation on Windows), with numbered controls.
- **`act`** runs a whole sequence (click, type, wait for the next screen, click again) in one
  call and replies with only what changed.

| Measured on Fedora 45 (warm) / GNOME 51.2 | Time |
| --- | --- |
| `see`, web page with 1450 nodes (Firefox / Chromium) | 27 / 65 ms |
| `see`, native GTK and Qt windows | 10–50 ms |
| `act`, one click including waiting for the page to settle | 140–170 ms |

Element clicks need no pointer, screen-sharing session, or window focus. Pixel tools remain
for canvases, games, and apps without an accessibility tree.

**On Linux, browsers need one switch**, then a browser restart. On Windows there is nothing to turn on:

```bash
agy-cursor a11y on     # sets org.gnome.desktop.interface toolkit-accessibility
agy-cursor see         # read the focused window
agy-cursor see firefox --find login
```

Set `AGY_CURSOR_ALL_TOOLS=1` to list the single-step `mouse_*` / `keyboard_*` tools as well.

---

## Features

- **Unified CLI & GUI MCP plugin**: installs once into `~/.gemini/config/plugins/agy-cursor` (Linux) or `%USERPROFILE%\.gemini\config\plugins\agy-cursor` (Windows).
- **One shared daemon**:
  - Linux/POSIX: private `AF_UNIX` socket (`0600`) with `fcntl.flock` lockfile.
  - Windows: loopback-only TCP (`127.0.0.1`, random port) secured with a 256-bit auth token (`hmac.compare_digest`) and `msvcrt.locking`.
- **Per-client coordinate isolation**: each MCP client tracks its own last screenshot mapping (`image` → `logical`), so concurrent CLI and GUI sessions never overwrite each other's coordinates.
- **Vision-friendly, fast screenshots**: lazy PipeWire `Gst.Sample` capture (zero 60 FPS buffer copies or `videoconvert` work while idle), `BGRx`/`BGRA`/`RGBx`/`RGBA`/`RGB`/`BGR` passthrough, SIMD `reduce()` + `BILINEAR` downscaling (`~4×` faster for JPEG including dropped `frame.copy()`, `~5.7×` faster for PNG vs `LANCZOS` + `optimize=True`; `LANCZOS` kept for cropped PNG regions), JPEG/PNG output (`max_width=1280`, `quality=76` defaults), `region` crop/zoom, optional translucent labeled coordinate grid (`grid=true`), and `screenshot_after=true` (`40 ms` default settle delay; `60 ms` for `keyboard_type`) on input actions.
- **Direct IPC & batched actions**: skips redundant `ping` round-trips when the daemon is running, exposes `batch_actions` to execute multi-step UI sequences in a single MCP turn, and batches Windows `KEYEVENTF_UNICODE` typing into chunked `SendInput` calls.
- **Accurate HiDPI & fractional scaling on GNOME/Mutter**:
  - Uses a built-in pure `Gio.DBus` `xdg-desktop-portal` client by default (avoids the `libportal 0.11.0` `persist_mode` bug on `xdg-desktop-portal 1.22+` while keeping persistent `restore_token` working).
  - Automatically works around the GNOME/Mutter 51.x fractional-scaling quirk where `NotifyPointerMotionAbsolute` validates bounds against logical `size` (rejecting buffer coords) yet scales internally by `logical / buffer`: anchors at a safe interior point `(logical_w/2, logical_h/2)` (never triggering the top-left hot corner) and finishes with exact 1:1 relative `NotifyPointerMotion`.
  - Automatically recovers from transient PipeWire `EOS` / stream errors and refuses to persist view-only (`devices=0`) restore tokens.
- **Layout-independent hotkeys & Unicode typing**:
  - Hotkeys (`ctrl+c`, `ctrl+v`, `ctrl+shift+t`, `super`, `alt+Tab`) use Linux evdev keycodes (portal/ydotool) or Win32 virtual keys (Windows), so shortcuts work identically on EN, RU, and other layouts.
  - Arbitrary UTF-8 text (Cyrillic, emoji, multiline) uses clipboard paste with automatic text-clipboard restoration on Linux, and direct `KEYEVENTF_UNICODE` injection (with batched UTF-16 surrogate pairs, leaving the clipboard untouched) on Windows.
- **Diagnostics built in**: run `agy-cursor doctor` to inspect your environment, selected backend, missing packages, and distro-specific install commands.

---

## Supported Environments

| Platform / Compositor | Backend | Capture | Input | Clipboard |
| --- | --- | --- | --- | --- |
| **GNOME / KDE Plasma (Wayland)** | `portal` (auto) | `xdg-desktop-portal` + PipeWire (`GStreamer`) | `RemoteDesktop` (built-in `Gio.DBus`; opt into `libportal` via `AGY_CURSOR_USE_LIBPORTAL=1`) | `wl-clipboard` |
| **Sway / Hyprland / River / Niri (wlroots)** | `wlroots` (auto) | `grim` | `ydotool` (pointer + keys) / `wtype` (keys) | `wl-clipboard` |
| **X11 (XFCE, Cinnamon, MATE, i3, X11 GNOME/KDE)** | `x11` (auto) | `scrot` / `import` / `ffmpeg` / `ImageGrab` | `xdotool` | `xclip` / `xsel` |
| **Windows 10 / 11** | `windows` (auto) | Win32 GDI `BitBlt` + live cursor (`PIL.ImageGrab` fallback) | Win32 `SendInput` + `KEYEVENTF_UNICODE` (Per-Monitor DPI Aware v2, multi-monitor) | Win32 Clipboard |

> **`see` / `act` on Windows**: element reads were checked with Windows Python under Wine, which does not implement UI Automation clicks and text entry. Check those on real Windows with `python tests/windows_live.py` (opens a small window for a few seconds).
>
> **Verification status**: Linux GNOME 51.2 / Wayland (`portal`) is tested live end-to-end (including fractional scaling `1920x1200` logical / `3200x2000` buffer, `restore_token`, capture, clipboard, keyboard, and exact cursor positioning). Measured live end-to-end latency on GNOME 51.2 (`1280x800` JPEG): `capture` **40–71 ms** (`96 KB`), `move` (`anchor` + relative) **2.63 ms**, `status` RPC **0.38 ms**, `connect` with `restore_token` **178.5 ms**. The `wlroots`, `x11`, and `windows` backends are covered by unit tests, struct ABI checks, and mocked calls; if you hit an issue on one of those environments, please open an issue with the output of `agy-cursor doctor`.

---

## Quick Start

### Linux

1. Clone the repository and run the installer:
   ```bash
   git clone https://github.com/vladimirmitnovitskiy/agy-cursor.git agy-cursor
   cd agy-cursor
   ./install.sh
   ```
   `install.sh` checks Python 3.10+, links `~/.local/bin/agy-cursor`, installs the global Antigravity plugin into `~/.gemini/config/plugins/agy-cursor` (writing the resolved binary path so desktop-launched GUI apps find it even if `~/.local/bin` is not in `PATH`), and runs `agy-cursor doctor`.

   Options:
   - `./install.sh --bin-dir /custom/bin --plugin-dir /custom/plugin`
   - `./install.sh --uninstall`

2. Install any missing system packages reported by `agy-cursor doctor`:

   **Wayland (GNOME / KDE Plasma — `portal`)**
   - Fedora:
     ```bash
     sudo dnf install python3-gobject python3-pillow gstreamer1-plugins-base pipewire-gstreamer wl-clipboard xdg-desktop-portal
     ```
   - Ubuntu / Debian:
     ```bash
     sudo apt install python3-gi python3-pil gir1.2-glib-2.0 gir1.2-gstreamer-1.0 gstreamer1.0-pipewire gstreamer1.0-plugins-base wl-clipboard xdg-desktop-portal
     ```
   - Arch Linux:
     ```bash
     sudo pacman -S python-gobject python-pillow gst-plugins-base gst-plugin-pipewire wl-clipboard xdg-desktop-portal
     ```
   - openSUSE:
     ```bash
     sudo zypper install python3-gobject python3-Pillow gstreamer-plugins-base pipewire-gstreamer wl-clipboard xdg-desktop-portal
     ```

   **Wayland (wlroots — Sway / Hyprland)**
   - Install `grim`, `ydotool` (with `ydotoold` running and access to `/dev/uinput`), `wlr-randr`, `wl-clipboard`, and `Pillow` (`python3-pillow` / `python3-pil`).

   **X11**
   - Install `xdotool`, `scrot` (or ImageMagick `import` / `ffmpeg`), `xclip` (or `xsel`), `xrandr`, and `Pillow`.

3. On **GNOME / KDE Wayland**, approve the one-time sharing dialog:
   ```bash
   agy-cursor connect
   ```
   Select your monitor **and make sure to enable the "Allow Remote Interaction" toggle**. A persistent `restore_token` is saved in `~/.local/state/agy-cursor/state.json` (`0600`) so future sessions reconnect silently.

### Windows 10 / 11

Requires **Python 3.10+** (`install.ps1` installs the package and `Pillow` automatically via `pip`, respecting virtual environments):

```powershell
git clone https://github.com/vladimirmitnovitskiy/agy-cursor.git agy-cursor
cd agy-cursor
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Uninstall:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall
```

> **Note (UIPI / UAC)**: Windows blocks `SendInput` from a standard (non-elevated) process into elevated administrator windows (such as Task Manager).

### Python package install (`pipx` / `uv` / `pip`)

```bash
pipx install --system-site-packages .
# or:
pip install --user .
```

(`--system-site-packages` is needed on Linux `portal` setups so Python can access system `gi` / GStreamer bindings.)

---

## Using with Antigravity (CLI & GUI)

After running the installer:
- **Antigravity CLI (`agy`)**: run `/mcp` (or restart `agy`) to load `agy-cursor`.
- **Antigravity GUI (App / IDE)**: check **Plugins → Installed → MCP Servers** (under the **Software Engineering** layout).

### MCP Tools

| Tool | Description |
| --- | --- |
| `see` | Read a window as text with numbered controls (`window`, `find`, `toolbar`, `max_lines`) |
| `act` | Run `steps` (`click`, `type`, `key`, `scroll`, `wait_for`, ...) by `ref`, `name`, or `x, y`; returns the changes |
| `screen_status` | Daemon state, active backend, `granted_devices`, `pointer_coord_space`, monitors, and warnings (no dialog) |
| `screen_connect` | Open or restore the desktop session (`reset_token=true` forces a fresh GNOME/KDE permission dialog) |
| `screen_disconnect` | Release held keys/buttons, stop streams, and close the portal session |
| `screen_capture` | Capture a monitor (`jpeg`/`png`, defaults `quality=76`, `max_width=1280`; supports `region`, `grid=true`, `grid_step`, `save_path`) |
| `mouse_move` | Absolute, relative (`relative=true`), or `smooth=true` move; optional `screenshot_after=true` and `delay_ms` |
| `mouse_click` | Click `left`/`right`/`middle`/`back`/`forward` (`clicks=1..5`, optional `x, y`, `screenshot_after=true`) |
| `mouse_button` | Low-level button `down` / `up` |
| `mouse_drag` | Smooth drag from `(start_x, start_y)` to `(end_x, end_y)` |
| `mouse_scroll` | Vertical (`dy > 0` down) and horizontal (`dx > 0` right) scroll |
| `keyboard_key` | Key or hotkey combo (`Return`, `Escape`, `ctrl+c`, `ctrl+shift+t`, `alt+Tab`, `super`, `win+d`) |
| `keyboard_type` | UTF-8 text input (`method="auto"\|"keysym"\|"clipboard"`, `paste_shortcut="ctrl+shift+v"` for Linux terminals) |
| `clipboard_get` / `clipboard_set` | Read / write plain UTF-8 clipboard text |
| `batch_actions` | Execute multiple steps (`move`, `click`, `button`, `drag`, `scroll`, `key`, `type`, `wait`, `capture`) in a single MCP turn with one optional final screenshot (`screenshot_after`, `delay_ms`, `max_width`, `quality`, `grid`) |

By default in MCP, coordinates use `coord_space="image"` (pixel coordinates directly in the most recent `screen_capture` image, automatically mapped through resizing and `region` crops). You can also pass `"logical"` or `"normalized"` (`0..1000`).

---

## Standalone CLI

```bash
agy-cursor doctor                   # inspect environment and dependencies
agy-cursor status                   # show daemon, backend, granted_devices, monitors
agy-cursor connect                  # open or restore session
agy-cursor connect --reset-token    # force a new GNOME/KDE permission dialog
agy-cursor screens                  # list monitors
agy-cursor screenshot shot.png --grid
agy-cursor move 960 600 --smooth
agy-cursor click 500 300 --button left
agy-cursor drag 200 200 600 400
agy-cursor scroll --dy 5
agy-cursor key ctrl+shift+t
agy-cursor type "Hello, мир!" --paste-shortcut ctrl+shift+v --enter
agy-cursor clipboard get
agy-cursor disconnect               # stop screen sharing indicator
agy-cursor stop                     # stop background daemon
```

---

## Configuration (Environment Variables)

| Variable | Values | Description |
| --- | --- | --- |
| `AGY_CURSOR_BACKEND` | `auto` \| `portal` \| `wlroots` \| `x11` \| `windows` | Force a specific backend instead of auto-detection |
| `AGY_CURSOR_POINTER_SPACE` | `auto` \| `anchor` \| `logical` \| `buffer` | Portal absolute pointer mode (`auto` picks `anchor` on GNOME/Mutter, `logical` elsewhere) |
| `AGY_CURSOR_USE_LIBPORTAL` | `1` | Opt into `libportal` (`Xdp`) instead of the built-in `Gio.DBus` portal client |

---

## Troubleshooting

- **Portal rejects input (`devices=0` / `missing remote input permission`)**: run `agy-cursor connect --reset-token`, select your monitor, and enable **Allow Remote Interaction** in the GNOME/KDE dialog.
- **Cursor hits the wrong spot on a scaled Wayland screen**: check `pointer_coord_space` in `agy-cursor status`; on GNOME/Mutter it should be `anchor`. Try `AGY_CURSOR_POINTER_SPACE=logical` or `buffer` if testing another compositor.
- **Daemon log**: `~/.local/state/agy-cursor/daemon.log` (Linux) or `%LOCALAPPDATA%\agy-cursor\state\daemon.log` (Windows).
- **Typing ASCII outputs Cyrillic on Linux**: an alternate layout is active; pass `method="clipboard"` (and `paste_shortcut="ctrl+shift+v"` in terminals).

---

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
agy plugin validate plugin --strict
```

## Security

- On Wayland `portal`, access is granted exclusively through the compositor's permission dialog and can be revoked at any time from the top-bar sharing indicator.
- No network ports are exposed externally: POSIX uses a `0600` Unix socket; Windows binds strictly to `127.0.0.1` with a 256-bit random token.
- Held mouse buttons and modifier keys are automatically released on disconnect or error (`portal` and `windows`).

## License

[MIT](LICENSE)
