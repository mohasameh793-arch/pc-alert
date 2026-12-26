"""PC Alert, the part that runs on each PC. Keeps one encrypted line open to the iPhone through the relay.

pc-alert                      install for this user, start with Windows, wait for the iPhone to find it
pc-alert --uninstall          remove it
pythonw pcalert.py            just run
"""
import asyncio, base64, collections, ctypes, json, os, platform, queue, shutil, signal, subprocess, sys, threading, time, traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import aiohttp, mss
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
import alert, control, wire

DATA = Path(os.environ.get("PCALERT_DATA") or Path(os.environ["LOCALAPPDATA"]) / "PCAlert" / "data")
CONFIG, SEEN, LOG = DATA / "config.json", DATA / "seen.json", DATA / "pcalert.log"
RELAY = os.environ.get("PCALERT_RELAY", "wss://pcalert.158-101-253-75.sslip.io/ws")
PIN = aiohttp.Fingerprint(bytes.fromhex("410f325253e2ec8a835999a824c6d1c98f7c8bddbe7be8a4df03d53b32cd7e9e"))  # the relay's own certificate
OWNER = Ed25519PublicKey.from_public_bytes(bytes.fromhex(  # only this iPhone can link a PC
    os.environ.get("PCALERT_OWNER", "c6c708b235675370a269d43accc47874c68caa28d5226b240e163b6e1a6e6a47")))
MAIL_AGE = 8 * 86400
VERSION = "1.6.2"  # bumped together with pyproject.toml; the PC checks GitHub and updates itself
VIDEO_BITS = 6_000_000  # per second at most; a still screen needs far less
VIDEO = os.environ.get("PCALERT_VIDEO") or Path(__file__).resolve().parent / "video.py"
REPO_VER = "https://raw.githubusercontent.com/mohasameh793-arch/pc-alert/main/pyproject.toml"
REPO_ZIP = "https://github.com/mohasameh793-arch/pc-alert/archive/main.zip"


def log(text):
    if LOG.exists() and LOG.stat().st_size > 500_000:
        LOG.replace(LOG.with_suffix(".old"))
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")


def make_code():
    import secrets
    a = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no confusing O/0/I/1
    return "".join(secrets.choice(a) for _ in range(8))


def get_video():
    """An update only brings our own files, so fetch the video library here. Until it is in, the tablet gets pictures."""
    import importlib, importlib.util
    if importlib.util.find_spec("av"):
        return
    uv = os.environ.get("UV") or shutil.which("uv") or str(Path.home() / ".local/bin/uv.exe")
    r = subprocess.run([uv, "pip", "install", "--python", sys.executable, "--only-binary", ":all:", "av==19.1.0"], capture_output=True, text=True, timeout=600,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    importlib.invalidate_caches()
    log("video library: " + ("installed" if r.returncode == 0 else r.stderr.strip()[-300:]))


def update_self():
    """Pull a newer version from GitHub and relaunch. No clicks: runs by itself."""
    import io, re, urllib.request, zipfile
    raw = urllib.request.urlopen(REPO_VER, timeout=20).read().decode("utf-8", "replace")
    m = re.search(r'version\s*=\s*"([\d.]+)"', raw)
    if not m or tuple(int(x) for x in m.group(1).split(".")) <= tuple(int(x) for x in VERSION.split(".")):
        return
    log("updating %s -> %s" % (VERSION, m.group(1)))
    z = zipfile.ZipFile(io.BytesIO(urllib.request.urlopen(REPO_ZIP, timeout=120).read()))
    for n in z.namelist():
        part = re.fullmatch(r"pc-alert-main/agent/(.+[^/])", n)
        if part:
            dest = HERE / part.group(1)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(z.read(n))
    log("updated, relaunching")
    os.execv(sys.executable, [sys.executable, str(HERE / "pcalert.py")])


def load_config():
    DATA.mkdir(parents=True, exist_ok=True)
    config = json.loads(CONFIG.read_text()) if CONFIG.exists() else {
        "key": base64.b64encode(os.urandom(32)).decode(), "name": platform.node(), "paired": False}
    if not config.get("code"):
        config["code"] = make_code()
    save_config(config)
    return config


def save_config(config):
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(config))
    tmp.replace(CONFIG)


class Notice(threading.Thread):
    """Shows the one window that links the iPhone. All tkinter work stays in this thread."""

    def __init__(self):
        super().__init__(daemon=True)
        self.todo = queue.Queue()

    def run(self):
        import tkinter as tk
        self.root = tk.Tk()
        self.root.withdraw()
        self.hello = None
        self.poll()
        self.root.mainloop()

    def poll(self):
        while not self.todo.empty():
            kind, value = self.todo.get()
            if kind == "hello" and value:
                self.show_hello(value)
            elif kind == "hello" and self.hello:
                self.hello.destroy()
                self.hello = None
        self.root.after(150, self.poll)

    def show_hello(self, code):
        import tkinter as tk
        w = self.hello = tk.Toplevel(self.root, bg="#C00D12")
        w.title("PC Alert")
        w.attributes("-topmost", True)
        tk.Label(w, text="Open PC Alert on your iPhone", bg="#C00D12", fg="#FFE600",
                 font=("Segoe UI", 22, "bold")).pack(padx=50, pady=(30, 4))
        tk.Label(w, text="On the same Wi-Fi, this PC shows up by itself.", bg="#C00D12", fg="white",
                 font=("Segoe UI", 13)).pack(padx=50)
        tk.Label(w, text="From another network, tap Add and type this code:", bg="#C00D12", fg="white",
                 font=("Segoe UI", 13)).pack(padx=50, pady=(14, 2))
        tk.Label(w, text=code, bg="#C00D12", fg="#FFE600",
                 font=("Consolas", 40, "bold")).pack(padx=50, pady=(0, 30))


class Speaker(threading.Thread):
    """Plays the audio the phone sends (16 kHz mono PCM) out of this PC's speakers."""
    def __init__(self):
        super().__init__(daemon=True)
        self.q = queue.Queue()
        self.device = None

    def feed(self, pcm):
        self.q.put(pcm)

    def set_device(self, device):
        self.device = device  # output-device index, or None for the system default

    def run(self):
        try:
            import array
            import sounddevice as sd
        except Exception as e:
            log("speaker off: %s" % type(e).__name__)
            while True:
                self.q.get()  # drop audio, never block the socket

        def first_output():
            for i, d in enumerate(sd.query_devices()):
                if d.get("max_output_channels", 0) > 0:
                    return i
            return None

        stream, opened, out_sr, ch = None, object(), 16000, 1
        pieces, loudest, where = 0, 0, ""
        while True:
            try:
                pcm = self.q.get(timeout=1)
            except queue.Empty:
                if pieces:  # one line per talk, to tell "nothing arrived" from "played somewhere else"
                    log("talk: %d pieces, loudest %d%%, on %s" % (pieces, loudest * 100 // 32768, where))
                    pieces = loudest = 0
                continue
            pieces += 1
            if stream is None or self.device != opened:
                try:
                    if stream:
                        stream.stop(); stream.close()
                    dev = self.device if self.device is not None else sd.default.device[1]
                    try:
                        info = sd.query_devices(dev)
                    except Exception:
                        dev = first_output(); info = sd.query_devices(dev)
                    if info.get("max_output_channels", 0) < 1:
                        dev = first_output(); info = sd.query_devices(dev)
                    ch = 2 if info.get("max_output_channels", 0) >= 2 else 1
                    # open at the device's own rate and channel count; it refuses anything else
                    out_sr = int(info.get("default_samplerate") or 48000)
                    stream = sd.RawOutputStream(samplerate=out_sr, channels=ch, dtype="int16", device=dev)
                    stream.start(); opened = self.device; where = info["name"]
                except Exception as e:
                    log("speaker device failed: %s: %s" % (type(e).__name__, str(e)[:140])); stream = None; continue
            try:
                # phone sends mono 16 kHz; match the device rate (nearest-sample) and channels
                src = array.array("h"); src.frombytes(pcm)
                loudest = max(loudest, max(map(abs, src), default=0))
                n = len(src) * out_sr // 16000
                out = array.array("h", bytes(2 * n * ch))
                for i in range(n):
                    v = src[i * 16000 // out_sr]
                    if ch == 1:
                        out[i] = v
                    else:
                        out[2 * i] = v; out[2 * i + 1] = v
                stream.write(out.tobytes())
            except Exception:
                pass


class Agent:
    def __init__(self, config, notice, main=None):
        """main: None for the iPhone's line; the tablet's line gets the iPhone's Agent and shares what must not happen twice."""
        self.config, self.notice, self.main, self.tablet = config, notice, main, None
        self.key = base64.b64decode(config["key"])
        self.session = self.ws = self.screen = None
        self.speaker = None
        self.held = set()
        self.view = {"left": 0, "top": 0, "width": 1, "height": 1}
        self.acks = asyncio.Semaphore(0)  # screen pictures the phone has received
        self.flight, self.landed = collections.deque(), asyncio.Event()  # sizes of video frames still on their way
        self.want_key = False
        self.status = {"watching": False, "control": False}
        self.seen = collections.deque(json.loads(SEEN.read_text()) if SEEN.exists() else [], maxlen=500)
        self.showing, self.late = asyncio.Lock(), asyncio.Lock()
        if main:
            main.tablet = self
            self.seen, self.showing, self.late = main.seen, main.showing, main.late
        self.tasks = set()

    def spawn(self, coroutine):
        t = asyncio.create_task(coroutine)
        self.tasks.add(t)
        t.add_done_callback(self.done)
        return t

    def done(self, t):
        self.tasks.discard(t)
        if not t.cancelled() and t.exception():
            log("task failed: %r" % t.exception())

    def show_status(self):
        pass  # the owner removed the on-screen banner; only the alert message shows

    # ---- sending

    async def send(self, kind, data):
        ws, session = self.ws, self.session
        if ws is None or session is None or ws.closed:
            raise ConnectionError("phone not connected")
        await ws.send_bytes(session.seal(kind, data))

    async def tell(self, **d):
        await self.send(wire.JSON, json.dumps(d, ensure_ascii=False).encode())

    # ---- connection

    async def self_update(self):
        if os.environ.get("PCALERT_DATA"):   # not during tests, which run from the repo folder
            return
        first = True
        while True:
            for job in (get_video, update_self):
                try:
                    if first and job is update_self:
                        await asyncio.sleep(120)
                    await asyncio.to_thread(job)
                except Exception as e:
                    log("%s failed: %s" % (job.__name__, type(e).__name__))
            first = False
            await asyncio.sleep(900)   # every 15 minutes

    async def run(self):
        if not self.main:
            asyncio.create_task(self.self_update())
        pause = 1
        while True:
            try:
                async with aiohttp.ClientSession() as http:
                    async with http.ws_connect(RELAY, ssl=PIN, heartbeat=25, max_msg_size=2**21) as ws:
                        self.ws = ws
                        self.private = X25519PrivateKey.generate()  # fresh each time, so an old link can't be repeated
                        hello = {"role": "pc"}
                        if self.main:
                            self.key = wire.tablet_key(self.main.key)
                        else:
                            hello["offer"] = {"name": self.config["name"], "code": self.config["code"],
                                              "pub": self.private.public_key().public_bytes_raw().hex()}
                        await ws.send_str(json.dumps({**hello, "token": wire.room_token(self.key)}))
                        started = time.time()
                        async for msg in ws:
                            try:
                                await self.receive(msg)
                            except (ValueError, KeyError, TypeError) as e:
                                log("ignored a message: %s" % type(e).__name__)
                        if time.time() - started > 30:
                            pause = 1
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as e:
                log("relay: %s" % type(e).__name__)
            self.phone_gone()
            self.ws = None
            await asyncio.sleep(pause)
            pause = min(pause * 2, 60)

    def phone_gone(self):
        if self.status["control"]:
            control.let_go(self.held)
        self.session = None
        if self.screen:
            self.screen.cancel()
            self.screen = None
        self.status.update(watching=False, control=False)
        self.show_status()

    async def receive(self, msg):
        if msg.type == aiohttp.WSMsgType.TEXT:  # from the relay itself
            d = json.loads(msg.data)
            if d.get("peer") is False:
                self.phone_gone()
            if "link" in d and not self.main:  # the iPhone adds this PC: switch to the key only the two of them know
                self.key = wire.link_key(self.private, bytes.fromhex(d["link"]["pub"]), bytes.fromhex(d["link"]["sig"]), OWNER)
                self.config["key"] = base64.b64encode(self.key).decode()
                self.linked()
                if self.tablet and self.tablet.ws:
                    await self.tablet.ws.close()  # its key follows this one
                await self.ws.close()
                return
            for item in d.get("mail", []):
                self.spawn(self.open_mail(item))
        elif msg.type == aiohttp.WSMsgType.BINARY:
            if msg.data[:1] == b"H" and len(msg.data) == 17:  # phone says hello: fresh keys for this visit
                self.phone_gone()
                mine = wire.new_nonce()
                session = wire.Session(self.key, msg.data[1:], mine, is_pc=True)
                await self.ws.send_bytes(b"H" + mine)
                self.session = session
                return
            if self.session is None:
                return
            kind, data = self.session.open(msg.data)
            if kind == wire.AUDIO:
                if self.speaker is None:
                    self.speaker = Speaker()
                    self.speaker.start()
                self.speaker.feed(data)
                return
            if not self.config["paired"]:
                self.linked()
            d = json.loads(data)
            if d["do"] == "touch":  # in order, no waiting
                if self.status["control"]:
                    control.touch(d, self.view, self.held)
            elif d["do"] == "got":
                self.acks.release()
                if self.flight:
                    self.flight.popleft()
                self.landed.set()
            elif d["do"] == "key":  # the tablet's video player needs a full picture to start from
                self.want_key = True
            else:
                self.spawn(self.reply(d))

    def linked(self):
        self.config["paired"] = True
        save_config(self.config)
        self.notice.todo.put(("hello", None))

    async def reply(self, d):
        try:
            result = await self.perform(d)
        except Exception as e:
            result = {"error": str(e) or type(e).__name__}
        try:
            await self.tell(re=d.get("id"), **(result or {}))
        except (ConnectionError, RuntimeError):
            pass

    async def perform(self, d):
        do, thread = d["do"], asyncio.to_thread
        if do == "hello":
            return {"name": self.config["name"], "volume": await thread(control.volume)}
        if do == "note":  # the phone reports why its mic failed
            log("phone: " + str(d["text"])[:300].replace("\n", " "))
            return None
        if do == "speakers":
            return {"speakers": await thread(control.output_devices)}
        if do == "speaker":
            if self.speaker is None:
                self.speaker = Speaker(); self.speaker.start()
            self.speaker.set_device(d.get("id"))
            return {}
        if do == "volume":
            return {"volume": await thread(control.volume, d.get("level"), d.get("mute"))}
        if do == "apps":
            return {"apps": await thread(control.running_apps)}
        if do == "installed":
            return {"installed": await thread(control.installed_apps)}
        if do == "open":
            return await thread(control.open_app, d["app"])
        if do == "close":
            return {"windows": await thread(control.close_app, d["pid"], d["started"], d.get("force") is True)}
        if do == "run":
            code, out = await thread(control.powershell, str(d["command"]))
            return {"code": code, "out": out}
        if do == "watch":
            if self.screen:
                self.screen.cancel()
                self.screen = None
            self.status.update(watching=d["on"] is True, control=d["on"] is True and d.get("control") is True)
            self.show_status()
            if not self.status["control"]:
                control.let_go(self.held)
            if d["on"] is not True:
                return None
            views = await thread(control.screens)
            n = d.get("screen", 1)
            self.view = views[n if n in range(len(views)) else 0]
            if self.screen:  # asked twice while we looked
                self.screen.cancel()
            if self.status["watching"]:
                self.screen = self.spawn(self.stream(self.view, d.get("width"), d.get("video") is True, [] if self.view is not views[0] else views[1:]))
            return {"screens": len(views) - 1}
        raise ValueError("unknown request")

    # ---- screen: at most two pictures on their way, so a slow phone gets fewer pictures instead of old ones

    async def live(self, view, width, each, card):
        """Video for the tablet, made by a process of its own (see video.py), so nothing it does can stop this program.
        Once compressed every frame must be sent, so on a slow line we wait before asking for the next one."""
        self.flight.clear()
        ask = {"view": view, "width": width, "bits": VIDEO_BITS, "each": each, "card": card}
        proc = await asyncio.create_subprocess_exec(sys.executable, str(VIDEO), json.dumps(ask), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                    stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        pids = [proc.pid]

        async def answer(seconds):
            async with asyncio.timeout(seconds):
                return await proc.stdout.readexactly(int.from_bytes(await proc.stdout.readexactly(4), "big"))
        try:
            pids.append(int.from_bytes(await answer(20), "big"))  # python.exe in a tool folder is only a starter for the real one
            got = json.loads(await answer(8))
            log("video: %dx%d %s" % (got["w"], got["h"], got["how"]))
            size = got["w"].to_bytes(2, "big") + got["h"].to_bytes(2, "big")
            while True:
                while len(self.flight) >= 10 or sum(self.flight) > VIDEO_BITS // 8 * 0.15:
                    self.landed.clear()
                    await self.landed.wait()
                proc.stdin.write(b"k" if self.want_key else b"n")
                self.want_key = False
                frame = await answer(4)
                if len(frame) > 1:
                    self.flight.append(len(frame))
                    await self.send(wire.VIDEO, frame[:1] + size + frame[1:])
        finally:
            if proc.returncode is None:
                for pid in reversed(pids):
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass

    async def stream(self, view, width=None, video=False, each=()):
        # the tablet asks for a sharper picture than the phone needs
        width = max(640, min(2560, int(width))) if width else 1920 if view["width"] * view["height"] > 4_000_000 else 1440
        card = True
        while video:
            began = time.monotonic()
            try:
                await self.live(view, width, each, card)
            except Exception as e:
                if self.ws is None or self.ws.closed or self.session is None:
                    return
                log("video stopped (%s): %r" % ("card" if card else "screenshots", e))
            # stuck or refused: try with screenshots, then send single pictures; after a good while start over
            if time.monotonic() - began > 30:
                card = True
            elif card:
                card = False
            else:
                video = False
        self.acks = asyncio.Semaphore(2)
        last = None
        loop = asyncio.get_running_loop()
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(1) as one:  # mss wants to stay in one thread
            sct = await loop.run_in_executor(one, mss.mss)
            try:
                while True:
                    began = time.monotonic()
                    picture, last = await loop.run_in_executor(one, control.grab, sct, last, view, width)
                    if picture:
                        await self.acks.acquire()
                        await self.send(wire.SCREEN, picture)
                    await asyncio.sleep(max(0.01, 0.08 - (time.monotonic() - began)))
            except (ConnectionError, RuntimeError):
                pass
            finally:
                one.submit(sct.close)

    # ---- mail: alerts and AI jobs, also ones sent while this PC was off

    async def open_mail(self, item):
        """Encrypted with the long-term key, since the PC may have been off. The id makes each one work once."""
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
        raw = base64.b64decode(item["blob"])
        try:
            box = ChaCha20Poly1305(wire.derive(self.key, b"", b"pcalert mail"))
            d = json.loads(box.decrypt(raw[:12], raw[12:], None))
        except (InvalidTag, ValueError):
            d = None
        ws = self.ws
        fresh = d and d["id"] not in self.seen and abs(time.time() - d["time"]) < MAIL_AGE
        if fresh:
            self.seen.append(d["id"])
            SEEN.write_text(json.dumps(list(self.seen)))
        if ws is not None and not ws.closed:
            await ws.send_str(json.dumps({"mail_done": item["id"]}))
        if not fresh:
            return
        late = time.time() - d["time"] > 120
        if d["type"] == "alert":
            text, color = alert.check_alert(d)
            note = time.strftime("Sent %a %H:%M", time.localtime(d["time"])) if late else ""

            async def put_up():
                async with self.showing:
                    shown = await asyncio.to_thread(alert.show, text, color, d.get("silent") is True, note)
                await self.report(shown=d["id"], ok=shown)
            if not late:
                return await put_up()
            async with self.late:  # several waiting messages: each gets read before the next
                await put_up()
                while alert.current and alert.current.poll() is None:
                    await asyncio.sleep(1)

    async def report(self, **d):
        try:
            await self.tell(**d)
        except (ConnectionError, RuntimeError):
            pass


def main():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    name = "PCAlertAgent" + ("" if "PCALERT_DATA" not in os.environ else "Test")
    for _ in range(12):  # on a self-update relaunch the old copy may take a moment to let go
        mutex = k.CreateMutexW(None, False, name)  # noqa: F841  kept until exit
        if ctypes.get_last_error() != 183:
            break
        k.CloseHandle(mutex)
        time.sleep(0.5)
    else:
        return
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # real pixels on every screen, also with different zoom levels
    config = load_config()
    alert.use(DATA)
    notice = Notice()
    notice.start()
    if not config["paired"]:
        notice.todo.put(("hello", config["code"]))

    async def both():
        phone = Agent(config, notice)
        await asyncio.gather(phone.run(), Agent(config, notice, phone).run())
    asyncio.run(both())


# ---- install

SOURCE = "https://github.com/mohasameh793-arch/pc-alert/archive/main.zip"


def startup_link():
    code, folder = control.powershell("[Environment]::GetFolderPath('Startup')")
    return Path(folder) / "PC Alert.lnk"


def stop_running():
    import psutil
    for p in psutil.process_iter(["name", "cmdline"]):
        line = p.info["cmdline"] or []
        if (p.info["name"] or "").lower().startswith("python") and p.pid != os.getpid() and any(a.endswith("pcalert.py") for a in line):
            p.kill()


def setup():
    """What `pc-alert` does: a normal, visible, per-user install."""
    if "--uninstall" in sys.argv:
        stop_running()
        startup_link().unlink(missing_ok=True)
        time.sleep(1)
        shutil.rmtree(DATA.parent, ignore_errors=True)
        print("PC Alert is removed. To delete the program files too, run: uv tool uninstall pc-alert")
        return
    print("PC Alert lets its owner's iPhone see and control this PC.")
    print("Only install it on a PC that is yours. A red bar shows on screen whenever it is being used.")
    if input("Install it on this PC? [y/N] ").strip().lower() not in ("y", "yes"):
        return
    stop_running()
    uv = os.environ.get("UV") or shutil.which("uv")
    if not uv:
        sys.exit("Install uv first:  winget install astral-sh.uv")
    if subprocess.run([uv, "tool", "install", "--force", "--refresh", "--python", "3.12", os.environ.get("PCALERT_SOURCE", SOURCE)]).returncode:
        sys.exit("The install did not work. Check the internet and try again.")
    tools = subprocess.run([uv, "tool", "dir"], capture_output=True, text=True, check=True).stdout.strip()
    env = Path(tools) / "pc-alert"
    pythonw, main_file = env / "Scripts" / "pythonw.exe", env / "Lib" / "site-packages" / "pcalert" / "pcalert.py"
    import comtypes.client
    s = comtypes.client.CreateObject("WScript.Shell", dynamic=True).CreateShortcut(str(startup_link()))
    s.TargetPath, s.Arguments, s.WorkingDirectory = str(pythonw), '"%s"' % main_file, str(main_file.parent)
    s.Save()
    subprocess.Popen([str(pythonw), str(main_file)], cwd=main_file.parent)
    print("Done. Open PC Alert on your iPhone, on the same Wi-Fi: this PC shows up there by itself. It starts with Windows from now on.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log(traceback.format_exc())
        raise
