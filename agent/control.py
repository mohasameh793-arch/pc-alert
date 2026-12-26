"""What the PC can do: list/open/close apps, run commands, volume, mouse and keyboard, screen pictures."""
import ctypes, io, json, os, re, subprocess, time
from ctypes import wintypes

import mss, psutil
from PIL import Image
from winput import INPUT, MOUSEINPUT, _U, hold, hotkey, send, type_text

user32 = ctypes.WinDLL("user32")
NO_WINDOW = subprocess.CREATE_NO_WINDOW
MAX_OUTPUT = 20_000


def powershell(command, timeout=60, limit=MAX_OUTPUT):
    """(exit code, output). The whole process tree is stopped at the timeout."""
    wrapped = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; $ProgressPreference='SilentlyContinue'; " + command
    p = subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", wrapped],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         creationflags=NO_WINDOW, cwd=os.path.expanduser("~"))
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            for child in psutil.Process(p.pid).children(recursive=True):
                child.kill()
        except psutil.Error:
            pass
        p.kill()
        out = p.communicate()[0] + b"\n(stopped: took longer than %d s)" % timeout
    text = out.decode("utf-8", "replace").strip()
    return p.returncode, text if len(text) <= limit else text[:limit] + "\n(cut)"


# ---- apps

ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.GetWindow.restype = wintypes.HWND


def windows():
    """[(hwnd, pid, title)] for what a person would call an open app."""
    found = []

    def visit(hwnd, _):
        h = wintypes.HWND(hwnd)
        cloaked = ctypes.c_int(0)
        ctypes.windll.dwmapi.DwmGetWindowAttribute(h, 14, ctypes.byref(cloaked), 4)
        tool = user32.GetWindowLongW(h, -20) & 0x80
        if user32.IsWindowVisible(h) and not user32.GetWindow(h, 4) and not tool and not cloaked.value:
            title = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(h, title, 256)
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            if title.value and title.value != "Program Manager" and pid.value != os.getpid():
                found.append((hwnd, pid.value, title.value))
        return True
    user32.EnumWindows(ENUMPROC(visit), 0)
    return found


def running_apps():
    apps = {}
    for _, pid, title in windows():
        if pid in apps:
            continue
        try:
            p = psutil.Process(pid)
            apps[pid] = {"pid": pid, "name": p.name().removesuffix(".exe"), "title": title,
                         "mb": p.memory_info().rss // 2**20, "started": p.create_time()}
        except psutil.Error:
            pass
    return sorted(apps.values(), key=lambda a: a["name"].lower())


def close_app(pid, started, force=False):
    """Ask the app to close, or end it. `started` guards against a pid that was reused meanwhile."""
    p = psutil.Process(int(pid))
    if abs(p.create_time() - float(started)) > 1:
        raise ValueError("that app already closed")
    if force:
        p.kill()
        return 0
    for hwnd, owner, _ in windows():
        if owner == p.pid:
            user32.PostMessageW(wintypes.HWND(hwnd), 0x0010, 0, 0)  # WM_CLOSE: the app may ask to save
    time.sleep(0.7)
    if not p.is_running():
        return 0
    # Explorer (the desktop/taskbar) never exits, so count its leftover windows instead of the process
    return sum(1 for _h, owner, _t in windows() if owner == p.pid)


_installed, _installed_at = [], 0.0


def installed_apps():
    global _installed, _installed_at
    if not _installed or time.time() - _installed_at > 600:
        code, out = powershell("ConvertTo-Json -Compress @(Get-StartApps | Select-Object Name,AppID)", limit=2_000_000)
        _installed = sorted(({"name": a["Name"], "id": a["AppID"]} for a in json.loads(out)),
                            key=lambda a: a["name"].lower())
        _installed_at = time.time()
    return _installed


def open_app(app_id):
    if app_id not in {a["id"] for a in installed_apps()}:  # only things in this PC's own Start menu
        raise ValueError("not an installed app")
    os.startfile("shell:AppsFolder\\" + app_id)


def find_app(name):
    """Best installed match for a name the AI gives, or None."""
    want = name.strip().lower()
    apps = installed_apps()
    for test in (lambda n: n == want, lambda n: n.startswith(want), lambda n: want in n):
        hits = [a for a in apps if test(a["name"].lower())]
        if hits:
            return min(hits, key=lambda a: len(a["name"]))


def open_url(url):
    if not re.fullmatch(r"https?://[^\s\"'<>]{3,2000}", url):
        raise ValueError("not a web address")
    os.startfile(url)


# ---- audio output devices (for push-to-talk)

def output_devices():
    import sounddevice as sd
    outs, seen = [], set()
    for i, d in enumerate(sd.query_devices()):
        name = d.get("name", "")
        if d.get("max_output_channels", 0) > 0 and name and name not in seen:
            seen.add(name)
            outs.append({"id": i, "name": name})
    return outs


# ---- volume

def volume(level=None, mute=None):
    import comtypes
    from pycaw.pycaw import AudioUtilities
    comtypes.CoInitialize()
    try:
        v = AudioUtilities.GetSpeakers().EndpointVolume
        if level is not None:
            v.SetMasterVolumeLevelScalar(max(0, min(100, int(level))) / 100, None)
        if mute is not None:
            v.SetMute(bool(mute), None)
        return {"level": round(v.GetMasterVolumeLevelScalar() * 100), "mute": bool(v.GetMute())}
    finally:
        comtypes.CoUninitialize()


# ---- mouse and keyboard; x and y are 0-1 across the picture the phone is looking at

BUTTONS = {"left": (0x2, 0x4), "right": (0x8, 0x10), "middle": (0x20, 0x40)}


def _mouse(flags, x=0, y=0, data=0):
    return INPUT(0, _U(mi=MOUSEINPUT(x, y, data, flags, 0, 0)))


def _at(x, y, view):
    """view: the part of the desktop in the picture. Windows wants 0-65535 across all screens together (0x4000)."""
    v = [user32.GetSystemMetrics(i) for i in (76, 77, 78, 79)]  # the whole desktop: left, top, width, height
    x = view["left"] + max(0.0, min(1.0, float(x))) * (view["width"] - 1)
    y = view["top"] + max(0.0, min(1.0, float(y))) * (view["height"] - 1)
    return _mouse(0xC001, round((x - v[0]) * 65535 / max(v[2] - 1, 1)), round((y - v[1]) * 65535 / max(v[3] - 1, 1)))


def touch(d, view, held):
    """One action from the phone's control screen. held: the keys and mouse button this device is holding right now."""
    kind = d["kind"]
    at = _at(d["x"], d["y"], view) if "x" in d else None
    if kind == "move":
        send([at] if at else [])
    elif kind == "click":
        down, up = BUTTONS[d.get("button", "left")]
        send(([at] if at else []) + [_mouse(down), _mouse(up)] * (2 if d.get("double") else 1))
    elif kind in ("down", "up"):
        (held.add if kind == "down" else held.discard)("mouse")
        send([at, _mouse(BUTTONS["left"][kind == "up"])])
    elif kind == "scroll":
        send([_mouse(0x800, data=max(-1200, min(1200, int(d["dy"]))) & 0xFFFFFFFF)])
    elif kind == "nudge":  # the phone's mouse pad: relative move, no fixed screen position
        send([_mouse(0x0001, int(d.get("dx", 0)), int(d.get("dy", 0)))])
    elif kind == "text":
        type_text(str(d["text"])[:2000])
    elif kind == "key":
        hotkey(str(d["key"])[:40])
    elif kind == "hold":  # a real keyboard on the tablet: every key down and up as it happens
        name, down = str(d["key"])[:12], d["down"] is True
        hold(name, down)
        (held.add if down else held.discard)(name)


def let_go(held):
    """The device left while holding something: never leave Ctrl or the mouse button stuck on the PC."""
    while held:
        name = held.pop()
        if name == "mouse":
            send([_mouse(BUTTONS["left"][1])])
        else:
            hold(name, False)


# ---- screen

def grab(sct, last, view, width=1440, quality=55):
    """(JPEG bytes, raw) of one screen or all of them, or (None, raw) when nothing changed."""
    shot = sct.grab(view)
    if last is not None and shot.raw == last:
        return None, last
    img = Image.frombuffer("RGB", shot.size, shot.raw, "raw", "BGRX")
    if img.width > width:
        img = img.resize((width, round(img.height * width / img.width)), Image.BILINEAR)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=quality)
    return out.getvalue(), bytes(shot.raw)


def screens():
    """[all screens together, the main one, the others...]"""
    with mss.mss() as sct:
        every, *each = sct.monitors
    each.sort(key=lambda m: (m["left"], m["top"]) != (0, 0))
    return [{k: m[k] for k in ("left", "top", "width", "height")} for m in [every] + each]
