"""The red full-screen alert: writes the HTML page, shows it above everything, plays the siren."""
import ctypes, html, math, struct, subprocess, threading, time, wave, winsound
from ctypes import wintypes
from pathlib import Path

HERE = Path(__file__).resolve().parent
COLORS = {"yellow": "#FFE600", "white": "#FFFFFF"}
MAX_CHARS = 500
SIREN_SECONDS = 60  # the sound stops by itself after this; the red screen stays
ALERT_HTML = SIREN = PROFILE = None  # set by use()
CHROME = next((p for p in (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe") if Path(p).exists()), None)

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>PC Alert</title><style>
@font-face { font-family: Hand; src: url(handwriting.ttf); font-weight: 100 800; }
* { box-sizing: border-box; margin: 0; }
html, body { height: 100%; overflow: hidden; }
body { background: #C00D12; color: COLOR; font-family: Hand, sans-serif; font-weight: 800;
       display: flex; flex-direction: column; padding: 4vh 4vw; gap: 3vh; animation: flash .35s 6 alternate; }
@keyframes flash { to { background: #7A0004; } }
main { flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center; }
p { max-width: 100%; text-align: center; white-space: pre-wrap; unicode-bidi: plaintext; line-height: 1.35; }
small { align-self: center; font-size: 2.6vh; }
small:empty { display: none; }
button { align-self: center; font: inherit; font-size: 3.4vh; padding: 1.4vh 5vw; border: 0; border-radius: 1.2vh;
         color: #8A0007; background: COLOR; cursor: pointer; }
button:disabled { opacity: .35; cursor: default; }
button:focus-visible { outline: .6vh solid #000; outline-offset: .4vh; }
@media (prefers-reduced-motion: reduce) { body { animation: none; } }
</style></head><body>
<main role="alert"><p id="msg" dir="auto">MESSAGE</p></main>
<small>NOTE</small>
<button id="ok" disabled>OK &nbsp;تمام</button>
<script>
const p = document.getElementById('msg'), box = p.parentElement, ok = document.getElementById('ok');
function fit() {  // biggest size that still fits the screen
  p.style.overflowWrap = 'normal';
  let lo = 20, hi = innerHeight;
  while (hi - lo > 1) {
    const mid = (lo + hi) / 2;
    p.style.fontSize = mid + 'px';
    if (p.scrollWidth <= box.clientWidth && p.offsetHeight <= box.clientHeight) lo = mid; else hi = mid;
  }
  p.style.fontSize = lo + 'px';
  if (p.scrollWidth > box.clientWidth) p.style.overflowWrap = 'anywhere';
}
document.fonts.load('800 40px Hand', 'aت').then(fit);
addEventListener('resize', fit);
// whoever is gaming is mashing keys and clicking: ignore the first moments so it can't vanish unseen
setTimeout(() => {
  ok.disabled = false;
  ok.onclick = () => close();
  addEventListener('keydown', e => { if (e.key === 'Escape') close(); });
}, 1500);
</script></body></html>"""


def use(folder):
    """Where the page, the sound and the browser profile are kept. The font goes next to the page."""
    global ALERT_HTML, SIREN, PROFILE
    ALERT_HTML, SIREN, PROFILE = folder / "alert.html", folder / "siren.wav", folder / "browser"
    (folder / "handwriting.ttf").write_bytes((HERE / "handwriting.ttf").read_bytes())


def render(text, color, note=""):
    # MESSAGE is replaced last so a message containing "COLOR" is left alone
    return PAGE.replace("COLOR", COLORS[color]).replace("NOTE", html.escape(note)).replace("MESSAGE", html.escape(text))


def check_alert(d):
    """(text, color) from a decrypted message, or ValueError."""
    if not isinstance(d.get("text"), str):
        raise ValueError("text missing")
    text, color = d["text"].strip(), d.get("color")
    if not text or len(text) > MAX_CHARS:
        raise ValueError("text must be 1-%d characters" % MAX_CHARS)
    if not isinstance(color, str) or color not in COLORS:
        raise ValueError("unknown color")
    return text, color


def make_siren():
    if SIREN.exists():
        return
    rate, frames, phase = 44100, bytearray(), 0.0
    for i in range(rate):  # 1 s loop: high-low-high-low
        phase += 2 * math.pi * (1175 if (i // (rate // 4)) % 2 == 0 else 780) / rate
        s = max(-1, min(1, 1.6 * math.sin(phase)))
        frames += struct.pack("<h", int(s * 24000))
    with wave.open(str(SIREN), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(bytes(frames))


user32 = ctypes.WinDLL("user32")
ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.GetForegroundWindow.restype = wintypes.HWND


def find_window(pid):
    found = []

    def visit(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(wintypes.HWND(hwnd)):
            name = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(wintypes.HWND(hwnd), name, 64)
            if name.value == "Chrome_WidgetWin_1":
                found.append(hwnd)
        return True
    user32.EnumWindows(ENUMPROC(visit), 0)
    return found[0] if found else None


def bring_up(hwnd):
    """Cover the main screen, above everything, and take the keyboard."""
    w, h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, w, h, 0x0040)  # HWND_TOPMOST, SWP_SHOWWINDOW
    if user32.GetForegroundWindow() != hwnd:
        user32.keybd_event(0x12, 0, 0, 0)  # Windows only lets us take focus right after a key press (Alt)
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(0x12, 0, 2, 0)


current = None  # the Chrome process showing the alert


def show(text, color, silent=False, note=""):
    """Put the alert on screen. True once its window is really up."""
    global current
    if current and current.poll() is None:
        current.kill()
        current.wait()
    ALERT_HTML.write_text(render(text, color, note), encoding="utf-8")
    proc = current = subprocess.Popen([
        CHROME, "--kiosk", "--app=" + ALERT_HTML.as_uri(), "--user-data-dir=" + str(PROFILE),
        "--window-position=0,0", "--no-first-run", "--no-default-browser-check",
        "--hide-crash-restore-bubble", "--disable-background-mode"])
    if silent:
        winsound.PlaySound(None, winsound.SND_PURGE)  # a siren from an earlier alert must not keep going
    else:
        make_siren()
        winsound.PlaySound(str(SIREN), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP)
    threading.Thread(target=silence_when_closed, args=(proc,), daemon=True).start()
    hwnd, end = None, time.time() + 8
    while not hwnd and time.time() < end and proc.poll() is None:
        time.sleep(0.05)
        hwnd = find_window(proc.pid)
    if not hwnd:
        return False
    for _ in range(8):  # Chrome and full-screen games both fight for the top in the first second
        bring_up(hwnd)
        time.sleep(0.15)
    return True


def silence_when_closed(proc):
    try:
        proc.wait(SIREN_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    if current is proc:  # a newer alert owns the sound now
        winsound.PlaySound(None, winsound.SND_PURGE)
