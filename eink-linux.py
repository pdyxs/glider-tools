"""Linux hotkey daemon for e-ink display control.

Equivalent of glider.lua (Hammerspoon) and glider.ahk (AutoHotkey) for Linux/GNOME/Wayland.
Uses evdev to read keyboard events directly — works on both Wayland and X11.

Hotkeys
-------
Ctrl+Shift+1–7    Glider/Mira mode switch (1–5 for Mira; 1–7 for Glider)
Ctrl+Shift+Space  Glider redraw / Mira refresh
Ctrl+Shift+=      Glider brightness up (per-mode; Mira/no display: shows notification)
Ctrl+Shift+-      Glider brightness down (per-mode; Mira/no display: shows notification)
Ctrl+Shift+]      Glider contrast up (per-mode; Mira/no display: shows notification)
Ctrl+Shift+[      Glider contrast down (per-mode; Mira/no display: shows notification)
Ctrl+Shift+0      Reset (inversion off, Dasung threshold reset, current mode's brightness/contrast reset)
Ctrl+Shift+\\     Theme toggle (dark/light)
Ctrl+Shift+I      Glider/Mira inversion toggle
Ctrl+Shift+F10    Laptop display on/off
Ctrl+Shift+F11    Glider output off/on (recovers a black panel after plug-in)
Ctrl+Shift+F12    Re-detect displays
Ctrl+Shift+'      Pen tablet -> Glider

Alt+Shift+1–4     Dasung mode (auto, text, graphic, video)
Alt+Shift+Space   Dasung refresh
Alt+Shift+=       Dasung threshold up
Alt+Shift+-       Dasung threshold down
Alt+Shift+0       Dasung reset (threshold + inversion)
Alt+Shift+\\      Theme toggle (dark/light)
Alt+Shift+I       Dasung inversion toggle
Alt+Shift+F12     Re-detect displays
Alt+Shift+'       Pen tablet -> Dasung

Ctrl+Alt+Shift+'  Pen tablet -> laptop screen

Requirements
------------
    sudo dnf install python3-evdev          # evdev
    sudo usermod -aG input $USER            # then log out/in
    # or install as a systemd user service — see eink-daemon.service
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading

try:
    import evdev
    from evdev import ecodes
except ImportError:
    sys.exit("evdev not found. Install with: sudo dnf install python3-evdev")

# ── Config ────────────────────────────────────────────────────────────────────

SCRIPT_DIR   = os.path.dirname(os.path.abspath(__file__))
GLIDER_PY    = os.path.join(SCRIPT_DIR, "glider.py")
MIRA_PY      = os.path.join(SCRIPT_DIR, "mira.py")
DASUNG_PY    = os.path.join(SCRIPT_DIR, "dasung253.py")
DISPLAY_PY   = os.path.join(SCRIPT_DIR, "display.py")

PYTHON       = sys.executable
STATE_FILE   = os.path.expanduser("~/.eink-state.json")

THRESHOLD_MIN     = 1
THRESHOLD_MAX     = 9
THRESHOLD_DEFAULT = 5

# Glider firmware tone range (fw/User/tone_lut.c: lightness_index/contrast_index clamp
# to these bounds), and the device's own out-of-the-box defaults.
LIGHTNESS_MIN, LIGHTNESS_MAX, LIGHTNESS_DEFAULT = -3, 3, 0
CONTRAST_MIN, CONTRAST_MAX, CONTRAST_DEFAULT = -1, 6, 1
TONE_STEP = 1

MODE_SWITCH_REDRAW_DELAY_S = 0.3   # trigger a redraw this long after a mode switch

GLIDER_FIRMWARE_MODES = {1: 3, 2: 4, 3: 5, 4: 6, 5: 2, 6: 1, 7: 7}
MIRA_MODES            = {1: "speed", 2: "text", 3: "image", 4: "video", 5: "read"}
GLIDER_MODE_LABELS    = {
    1: "Browsing (Bayer)", 2: "Watching (Blue Noise)", 3: "Typing (Fast Grey)",
    4: "Reading (Auto LUT)", 5: "Binary (no dither)",
    6: "16-level + error diffusion", 7: "Auto LUT + error diffusion",
}
DASUNG_MODES  = {1: "auto", 2: "text", 3: "graphic", 4: "video"}
DASUNG_LABELS = {1: "Auto", 2: "Text", 3: "Graphic", 4: "Video"}

# ── State ─────────────────────────────────────────────────────────────────────

state = {
    "modeLevel":       {},     # not used on Linux (no gamma API), kept for JSON compat with macOS
    "dasungThreshold": THRESHOLD_DEFAULT,
    "gliderInverted":  False,
    "dasungInverted":  False,
    "gliderModeTone":  {},     # {str(mode): {"lightness": int, "contrast": int}} — per-mode tone,
                               # applied via the firmware's native SETTONE command on mode switch.
}
current_mode = None

# Detected devices (populated by detect_displays)
glider_connected = False
mira_connected   = False
dasung_port      = None   # e.g. "/dev/ttyUSB0"


def load_state() -> None:
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        state.update({k: v for k, v in data.items() if k in state})
    except (OSError, json.JSONDecodeError):
        pass


def save_state() -> None:
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)
    except OSError as e:
        print(f"save_state error: {e}", flush=True)


# ── Display detection ─────────────────────────────────────────────────────────

def detect_displays(quiet: bool = False) -> None:
    """With quiet=True, only notify if the set of displays changed."""
    global glider_connected, mira_connected, dasung_port
    before = (glider_connected, mira_connected, dasung_port)

    # Glider / Mira via USB HID
    glider_connected = False
    mira_connected   = False
    try:
        import hid
        # Filter by vid/pid: an unfiltered hid.enumerate() probes every HID
        # device on the bus and stalls ~4s on this machine's hubs/adapters,
        # which delayed every hotkey since detection runs on each press.
        glider_connected = bool(hid.enumerate(0x1209, 0xAE86))
        mira_connected   = bool(hid.enumerate(0x0416, 0x5020))
    except Exception as e:
        print(f"HID detection error: {e}", flush=True)

    # Dasung via USB serial (CH340)
    dasung_port = None
    try:
        import serial.tools.list_ports
        for p in serial.tools.list_ports.comports():
            if p.vid == 0x1A86 and p.pid == 0x7523:
                dasung_port = p.device
                break
    except Exception as e:
        print(f"Serial detection error: {e}", flush=True)

    parts = []
    if glider_connected:
        parts.append("Glider")
    if mira_connected:
        parts.append("Mira")
    if dasung_port:
        parts.append(f"Dasung ({dasung_port})")
    if quiet and (glider_connected, mira_connected, dasung_port) == before:
        return
    notify("E-ink displays: " + (", ".join(parts) if parts else "none detected"))


def eink_label() -> str:
    if glider_connected:
        return "Glider"
    if mira_connected:
        return "Mira"
    return "E-ink"


def eink_connected() -> bool:
    return glider_connected or mira_connected


# ── Subprocess helpers ────────────────────────────────────────────────────────

def run(*args: str) -> None:
    """Fire-and-forget subprocess."""
    subprocess.Popen([PYTHON] + list(args),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def notify(msg: str) -> None:
    """Show a desktop notification (requires notify-send)."""
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-t", "2000", "--urgency=low", "E-ink", msg],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"[notify] {msg}", flush=True)


# ── Actions ───────────────────────────────────────────────────────────────────

def get_mode_tone(mode: int) -> dict:
    return state["gliderModeTone"].get(str(mode),
        {"lightness": LIGHTNESS_DEFAULT, "contrast": CONTRAST_DEFAULT})


def apply_glider_tone(mode: int) -> None:
    # "tone" sends settone+redraw over one device connection (see glider.py) —
    # no mode change involved here, so no extra settle delay is needed.
    tone = get_mode_tone(mode)
    run(GLIDER_PY, "tone", str(tone["lightness"]), str(tone["contrast"]))


def action_switch_mode(mode: int) -> None:
    global current_mode
    current_mode = mode

    if glider_connected:
        fw = GLIDER_FIRMWARE_MODES.get(mode, mode)
        tone = get_mode_tone(mode)
        # "modetone" sends setmode+settone+redraw over one device connection,
        # with the settle delay setmode's async redraw needs baked in — see
        # glider.py's MODE_SWITCH_SETTLE_S.
        run(GLIDER_PY, "modetone", str(fw), str(tone["lightness"]), str(tone["contrast"]))
        label = GLIDER_MODE_LABELS.get(mode, str(mode))
        inv = "  [inv]" if state["gliderInverted"] else ""
        notify(f"Glider  mode {mode}: {label}{inv}")

    elif mira_connected:
        name = MIRA_MODES.get(mode)
        if name:
            run(MIRA_PY, "setmode", name)
            notify(f"Mira  mode {mode}: {name.capitalize()}")
            asyncio.get_running_loop().call_later(MODE_SWITCH_REDRAW_DELAY_S, lambda: run(MIRA_PY, "refresh"))
        else:
            notify(f"Mira: no mode {mode}")

    else:
        notify("No e-ink display detected")

    save_state()


def action_redraw() -> None:
    if glider_connected:
        run(GLIDER_PY, "redraw")
        notify("Glider  redraw")
    elif mira_connected:
        run(MIRA_PY, "refresh")
        notify("Mira  refresh")
    else:
        notify("No e-ink display detected")


def action_glider_tone(field: str, lo: int, hi: int, delta: int, label: str) -> None:
    if not glider_connected:
        notify(f"{eink_label()}: {label} adjustment not supported")
        return
    if current_mode is None:
        notify("Glider: switch to a mode first")
        return
    tone = dict(get_mode_tone(current_mode))
    tone[field] = max(lo, min(hi, tone[field] + delta))
    state["gliderModeTone"][str(current_mode)] = tone
    save_state()
    apply_glider_tone(current_mode)
    notify(f"Glider  mode {current_mode}  {label} {tone[field]:+d}")


def action_brightness_up() -> None:
    action_glider_tone("lightness", LIGHTNESS_MIN, LIGHTNESS_MAX, +TONE_STEP, "brightness")


def action_brightness_down() -> None:
    action_glider_tone("lightness", LIGHTNESS_MIN, LIGHTNESS_MAX, -TONE_STEP, "brightness")


def action_contrast_up() -> None:
    action_glider_tone("contrast", CONTRAST_MIN, CONTRAST_MAX, +TONE_STEP, "contrast")


def action_contrast_down() -> None:
    action_glider_tone("contrast", CONTRAST_MIN, CONTRAST_MAX, -TONE_STEP, "contrast")


def action_reset() -> None:
    state["gliderInverted"] = False
    state["dasungThreshold"] = THRESHOLD_DEFAULT
    state["dasungInverted"] = False
    if current_mode is not None:
        state["gliderModeTone"][str(current_mode)] = \
            {"lightness": LIGHTNESS_DEFAULT, "contrast": CONTRAST_DEFAULT}
        if glider_connected:
            apply_glider_tone(current_mode)
    save_state()
    if dasung_port:
        run(DASUNG_PY, "setthreshold", str(THRESHOLD_DEFAULT))
    notify("E-ink  reset")


def action_theme_toggle() -> None:
    run(DISPLAY_PY, "theme", "toggle")
    notify("Theme toggled")


def action_eink_invert() -> None:
    if not eink_connected():
        notify("No e-ink display detected")
        return
    state["gliderInverted"] = not state["gliderInverted"]
    save_state()
    # TODO: call display.py invert once Linux inversion is implemented
    run(DISPLAY_PY, "invert", "toggle")
    label = eink_label()
    notify(f"{label}  {'inverted' if state['gliderInverted'] else 'normal'}")


def action_redetect() -> None:
    detect_displays()


def action_glider_reconnect() -> None:
    """Toggle the Glider's output on the host. Runs in a thread: it takes ~3 s."""
    def worker() -> None:
        result = subprocess.run([PYTHON, DISPLAY_PY, "reconnect"],
                                capture_output=True, text=True)
        if result.returncode != 0:
            notify((result.stderr or result.stdout).strip() or "Glider reconnect failed")
    notify("Glider  reconnecting output…")
    threading.Thread(target=worker, daemon=True).start()


def action_laptop_toggle() -> None:
    result = subprocess.run([PYTHON, DISPLAY_PY, "laptop", "toggle"],
                            capture_output=True, text=True)
    if result.returncode != 0:
        notify((result.stderr or result.stdout).strip() or "Laptop display toggle failed")


def action_pen_target(target: str, label: str) -> None:
    result = subprocess.run([PYTHON, DISPLAY_PY, "pen", target],
                            capture_output=True, text=True)
    if result.returncode != 0:
        notify((result.stderr or result.stdout).strip() or "Pen mapping failed")
    else:
        notify(f"Pen tablet -> {label}")


# ── Dasung-specific actions ───────────────────────────────────────────────────

def action_dasung_mode(mode: int) -> None:
    name = DASUNG_MODES.get(mode)
    if not name:
        return
    if not dasung_port:
        notify("Dasung not detected")
        return
    run(DASUNG_PY, "setmode", name)
    notify(f"Dasung  {DASUNG_LABELS[mode]} mode")


def action_dasung_refresh() -> None:
    if not dasung_port:
        notify("Dasung not detected")
        return
    run(DASUNG_PY, "refresh")
    notify("Dasung  refresh")


def action_dasung_threshold(delta: int) -> None:
    if not dasung_port:
        notify("Dasung not detected")
        return
    t = max(THRESHOLD_MIN, min(THRESHOLD_MAX, state["dasungThreshold"] + delta))
    state["dasungThreshold"] = t
    save_state()
    run(DASUNG_PY, "setthreshold", str(t))
    direction = "up" if delta > 0 else "down"
    notify(f"Dasung  threshold {t}  ({direction})")


def action_dasung_reset() -> None:
    if not dasung_port:
        notify("Dasung not detected")
        return
    state["dasungThreshold"] = THRESHOLD_DEFAULT
    state["dasungInverted"] = False
    save_state()
    run(DASUNG_PY, "setthreshold", str(THRESHOLD_DEFAULT))
    notify("Dasung  reset")


def action_dasung_invert() -> None:
    if not dasung_port:
        notify("Dasung not detected")
        return
    state["dasungInverted"] = not state["dasungInverted"]
    save_state()
    # TODO: call display.py invert once Linux inversion is implemented
    run(DISPLAY_PY, "invert", "toggle")
    notify(f"Dasung  {'inverted' if state['dasungInverted'] else 'normal'}")


# ── Keyboard state ────────────────────────────────────────────────────────────

pressed = set()   # currently-held evdev keycodes

CTRL_KEYS  = frozenset({ecodes.KEY_LEFTCTRL,  ecodes.KEY_RIGHTCTRL})
SHIFT_KEYS = frozenset({ecodes.KEY_LEFTSHIFT, ecodes.KEY_RIGHTSHIFT})
ALT_KEYS   = frozenset({ecodes.KEY_LEFTALT,   ecodes.KEY_RIGHTALT})


def has_ctrl()  -> bool: return bool(pressed & CTRL_KEYS)
def has_shift() -> bool: return bool(pressed & SHIFT_KEYS)
def has_alt()   -> bool: return bool(pressed & ALT_KEYS)


# ── Key → action maps ─────────────────────────────────────────────────────────

# Built after all action_* functions are defined (see register_bindings below)
CTRL_SHIFT_BINDINGS: dict = {}
ALT_SHIFT_BINDINGS:  dict = {}
CTRL_ALT_SHIFT_BINDINGS: dict = {}


def register_bindings() -> None:
    CTRL_SHIFT_BINDINGS.update({
        ecodes.KEY_1:         lambda: action_switch_mode(1),
        ecodes.KEY_2:         lambda: action_switch_mode(2),
        ecodes.KEY_3:         lambda: action_switch_mode(3),
        ecodes.KEY_4:         lambda: action_switch_mode(4),
        ecodes.KEY_5:         lambda: action_switch_mode(5),
        ecodes.KEY_6:         lambda: action_switch_mode(6),
        ecodes.KEY_7:         lambda: action_switch_mode(7),
        ecodes.KEY_SPACE:     action_redraw,
        ecodes.KEY_EQUAL:     action_brightness_up,
        ecodes.KEY_MINUS:     action_brightness_down,
        ecodes.KEY_RIGHTBRACE: action_contrast_up,
        ecodes.KEY_LEFTBRACE:  action_contrast_down,
        ecodes.KEY_0:         action_reset,
        ecodes.KEY_BACKSLASH: action_theme_toggle,
        ecodes.KEY_I:         action_eink_invert,
        ecodes.KEY_F10:       action_laptop_toggle,
        ecodes.KEY_F11:       action_glider_reconnect,
        ecodes.KEY_F12:       action_redetect,
        ecodes.KEY_APOSTROPHE: lambda: action_pen_target("glider", "Glider"),
    })
    ALT_SHIFT_BINDINGS.update({
        ecodes.KEY_1:         lambda: action_dasung_mode(1),
        ecodes.KEY_2:         lambda: action_dasung_mode(2),
        ecodes.KEY_3:         lambda: action_dasung_mode(3),
        ecodes.KEY_4:         lambda: action_dasung_mode(4),
        ecodes.KEY_SPACE:     action_dasung_refresh,
        ecodes.KEY_EQUAL:     lambda: action_dasung_threshold(+1),
        ecodes.KEY_MINUS:     lambda: action_dasung_threshold(-1),
        ecodes.KEY_0:         action_dasung_reset,
        ecodes.KEY_BACKSLASH: action_theme_toggle,
        ecodes.KEY_I:         action_dasung_invert,
        ecodes.KEY_F12:       action_redetect,
        ecodes.KEY_APOSTROPHE: lambda: action_pen_target("dasung", "Paperlike"),
    })
    CTRL_ALT_SHIFT_BINDINGS.update({
        ecodes.KEY_APOSTROPHE: lambda: action_pen_target("laptop", "laptop screen"),
    })


def dispatch(keycode: int) -> None:
    """Fire the action for the current modifier+key combination, if any."""
    ctrl  = has_ctrl()
    shift = has_shift()
    alt   = has_alt()

    if ctrl and shift and alt:
        action = CTRL_ALT_SHIFT_BINDINGS.get(keycode)
    elif ctrl and shift and not alt:
        action = CTRL_SHIFT_BINDINGS.get(keycode)
    elif alt and shift and not ctrl:
        action = ALT_SHIFT_BINDINGS.get(keycode)
    else:
        return

    if action:
        try:
            # Re-detect on every press (~40ms) so plugging or unplugging a
            # display, or its USB showing up late after resume, is picked up
            # without the re-detect hotkey.
            if action not in (action_redetect, action_theme_toggle,
                              action_glider_reconnect, action_laptop_toggle):
                detect_displays(quiet=True)
            action()
        except Exception as e:
            print(f"action error: {e}", flush=True)


# ── Device management ─────────────────────────────────────────────────────────

def find_keyboards() -> list:
    """Return all evdev devices that look like real keyboards."""
    result = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
            caps = dev.capabilities()
            if ecodes.EV_KEY in caps:
                keys = caps[ecodes.EV_KEY]
                if ecodes.KEY_A in keys and ecodes.KEY_LEFTCTRL in keys:
                    result.append(dev)
        except OSError:
            pass
    return result


async def handle_device(device: evdev.InputDevice) -> None:
    """Read key events from one device until it's removed or errors."""
    print(f"Listening on {device.path}  {device.name}", flush=True)
    try:
        async for event in device.async_read_loop():
            if event.type != ecodes.EV_KEY:
                continue
            if event.value == 1:    # key down
                pressed.add(event.code)
                dispatch(event.code)
            elif event.value == 0:  # key up
                pressed.discard(event.code)
    except OSError:
        print(f"Device removed: {device.path}", flush=True)
    finally:
        # Clear any modifier state this device was holding
        pressed.difference_update(CTRL_KEYS | SHIFT_KEYS | ALT_KEYS)


async def run_listener() -> None:
    """Start listeners on all keyboards; re-scan when a device is removed."""
    while True:
        keyboards = find_keyboards()
        if not keyboards:
            print("No keyboard devices found — retrying in 5s…", flush=True)
            await asyncio.sleep(5)
            continue

        tasks = [asyncio.create_task(handle_device(dev)) for dev in keyboards]
        # Wait for any one device to disconnect, then re-scan
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in tasks:
            t.cancel()
        await asyncio.sleep(1)   # brief pause for udev to settle


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    load_state()
    detect_displays()
    register_bindings()
    print("E-ink hotkey daemon started. Press Ctrl+C to stop.", flush=True)
    try:
        asyncio.run(run_listener())
    except KeyboardInterrupt:
        pass
    print("E-ink hotkey daemon stopped.", flush=True)


if __name__ == "__main__":
    main()
