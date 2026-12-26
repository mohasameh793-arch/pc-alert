"""Keyboard output via Win32 SendInput: hotkeys ("ctrl+shift+m"), unicode text, media keys."""
import ctypes
import time
from ctypes import wintypes

user32 = ctypes.windll.user32
KEYUP, UNICODE, EXTENDED = 0x2, 0x4, 0x1
ULONG_PTR = ctypes.c_size_t


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _U(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]

VK = {"ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "cmd": 0x5B,
      "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09, "space": 0x20,
      "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23,
      "pageup": 0x21, "pagedown": 0x22, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
      "printscreen": 0x2C, "capslock": 0x14, "pause": 0x13,
      ";": 0xBA, "=": 0xBB, ",": 0xBC, "-": 0xBD, ".": 0xBE, "/": 0xBF, "`": 0xC0,
      "[": 0xDB, "\\": 0xDC, "]": 0xDD, "'": 0xDE,
      "playpause": 0xB3, "next": 0xB0, "prev": 0xB1, "stop": 0xB2,
      "volup": 0xAF, "voldown": 0xAE, "mute": 0xAD}
VK.update({"rshift": 0xA1, "rctrl": 0xA3, "ralt": 0xA5, "rwin": 0x5C, "apps": 0x5D, "numlock": 0x90, "scrolllock": 0x91,
           "num*": 0x6A, "num+": 0x6B, "num-": 0x6D, "num.": 0x6E, "num/": 0x6F, "\\2": 0xE2})
VK.update({f"num{i}": 0x60 + i for i in range(10)})
VK.update({f"f{i}": 0x6F + i for i in range(1, 25)})
EXTENDED_VK = {0x2D, 0x2E, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0x5B, 0x5C, 0x5D, 0xA3, 0xA5, 0x6F, 0x90}


def vk_of(name):
    name = name.strip().lower()
    if name in VK:
        return VK[name]
    if len(name) == 1 and name.isalnum():
        return ord(name.upper())
    raise ValueError(f"unknown key: {name}")


def parse(combo):
    """'Ctrl+Shift+M' -> [0x11, 0x10, 0x4D]. Raises ValueError for unknown keys."""
    parts = [p for p in combo.replace(" ", "").split("+") if p] if combo.strip() != "+" else ["="]
    if not parts:
        raise ValueError("empty hotkey")
    return [vk_of(p) for p in parts]


def _key(vk, up=False):
    flags = (KEYUP if up else 0) | (EXTENDED if vk in EXTENDED_VK else 0)
    return INPUT(1, _U(ki=KEYBDINPUT(vk, 0, flags, 0, 0)))


def hold(name, down):
    """One real key going down or up, with its scan code, so games and the PC's own keyboard language see it."""
    vk = vk_of(name)
    k = _key(vk, not down)
    k.u.ki.wScan = user32.MapVirtualKeyW(vk, 0)
    send([k])


def send(inputs):
    arr = (INPUT * len(inputs))(*inputs)
    user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))


def hotkey(combo):
    vks = parse(combo)
    send([_key(v) for v in vks] + [_key(v, True) for v in reversed(vks)])


def tap(name):
    hotkey(name)


def type_text(text):
    for ch in text.replace("\r\n", "\n"):
        if ch == "\n":
            send([_key(0x0D), _key(0x0D, True)])
            continue
        code = ord(ch)
        units = [code] if code <= 0xFFFF else [0xD800 + ((code - 0x10000) >> 10), 0xDC00 + ((code - 0x10000) & 0x3FF)]
        ev = []
        for u in units:  # surrogate pairs (emoji) go as two UTF-16 units
            ev += [INPUT(1, _U(ki=KEYBDINPUT(0, u, UNICODE, 0, 0))), INPUT(1, _U(ki=KEYBDINPUT(0, u, UNICODE | KEYUP, 0, 0)))]
        send(ev)
        time.sleep(0.002)


if __name__ == "__main__":
    assert parse("Ctrl+Shift+M") == [0x11, 0x10, 0x4D]
    assert parse("alt+left") == [0x12, 0x25] and parse("F5") == [0x74] and parse("win+.") == [0x5B, 0xBE]
    try:
        parse("ctrl+nope")
        raise AssertionError
    except ValueError:
        pass
    assert ctypes.sizeof(INPUT) in (28, 40)
    print("winput ok")
