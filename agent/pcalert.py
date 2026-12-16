"""PC Alert, the part that runs on each PC. Keeps one encrypted line open to the iPhone through the relay.

pc-alert                      install for this user, start with Windows, wait for the iPhone to find it
pc-alert --uninstall          remove it
pythonw pcalert.py            just run
"""
import asyncio, base64, collections, ctypes, json, os, platform, queue, shutil, subprocess, sys, threading, time, traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import aiohttp, mss
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
import ai, alert, control, wire

DATA = Path(os.environ.get("PCALERT_DATA") or Path(os.environ["LOCALAPPDATA"]) / "PCAlert" / "data")
CONFIG, SEEN, LOG = DATA / "config.json", DATA / "seen.json", DATA / "pcalert.log"
RELAY = os.environ.get("PCALERT_RELAY", "wss://pcalert.158-101-253-75.sslip.io/ws")
PIN = aiohttp.Fingerprint(bytes.fromhex("410f325253e2ec8a835999a824c6d1c98f7c8bddbe7be8a4df03d53b32cd7e9e"))  # the relay's own certificate
OWNER = Ed25519PublicKey.from_public_bytes(bytes.fromhex(  # only this iPhone can link a PC
    os.environ.get("PCALERT_OWNER", "c6c708b235675370a269d43accc47874c68caa28d5226b240e163b6e1a6e6a47")))
MAIL_AGE = 8 * 86400


def log(text):
    if LOG.exists() and LOG.stat().st_size > 500_000:
        LOG.replace(LOG.with_suffix(".old"))
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")


def load_config():
    DATA.mkdir(parents=True, exist_ok=True)
    if CONFIG.exists():
        return json.loads(CONFIG.read_text())
    config = {"key": base64.b64encode(os.urandom(32)).decode(), "name": platform.node(), "paired": False}
    save_config(config)
    return config


def save_config(config):
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(config))
    tmp.replace(CONFIG)


class Notice(threading.Thread):
    """Whoever sits at the PC always sees when the phone is watching, controlling or letting the AI work.
    Also shows the first window. All tkinter work stays in this thread."""

    def __init__(self):
        super().__init__(daemon=True)
        self.todo = queue.Queue()

    def run(self):
        import tkinter as tk
        self.root = tk.Tk()
        self.root.withdraw()
        bar = self.bar = tk.Toplevel(self.root)
        bar.withdraw()
        bar.overrideredirect(True)
        bar.attributes("-topmost", True)
        self.label = tk.Label(bar, bg="#C00D12", fg="white", font=("Segoe UI", 11, "bold"), padx=14, pady=5)
        self.label.pack()
        self.hello = None
        self.poll()
        self.root.mainloop()

    def poll(self):
        while not self.todo.empty():
            kind, value = self.todo.get()
            if kind == "bar" and value:
                self.label.config(text=value)
                self.bar.update_idletasks()
                self.bar.geometry("+%d+0" % ((self.bar.winfo_screenwidth() - self.bar.winfo_reqwidth()) // 2))
                self.bar.deiconify()
                self.bar.lift()
            elif kind == "bar":
                self.bar.withdraw()
            elif kind == "hello" and value:
                self.show_hello()
            elif kind == "hello" and self.hello:
                self.hello.destroy()
                self.hello = None
        self.root.after(150, self.poll)

    def show_hello(self):
        import tkinter as tk
        w = self.hello = tk.Toplevel(self.root, bg="#C00D12")
        w.title("PC Alert")
        w.attributes("-topmost", True)
        tk.Label(w, text="Open PC Alert on your iPhone", bg="#C00D12", fg="#FFE600",
                 font=("Segoe UI", 22, "bold")).pack(padx=40, pady=(30, 6))
        tk.Label(w, text="Use the same Wi-Fi as this PC. %s shows up there by itself." % platform.node(), bg="#C00D12", fg="white",
                 font=("Segoe UI", 13)).pack(padx=40, pady=(0, 30))


class Agent:
    def __init__(self, config, notice):
        self.config, self.notice = config, notice
        self.key = base64.b64decode(config["key"])
        self.session = self.ws = self.screen = self.ai_task = None
        self.view = {"left": 0, "top": 0, "width": 1, "height": 1}
        self.history = []
        self.waiting = {}                 # AI model calls and owner questions: id -> Future
        self.acks = asyncio.Semaphore(0)  # screen pictures the phone has received
        self.status = {"watching": False, "control": False, "ai": False}
        self.seen = collections.deque(json.loads(SEEN.read_text()) if SEEN.exists() else [], maxlen=500)
        self.showing, self.late = asyncio.Lock(), asyncio.Lock()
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
        # the owner asked for a quiet PC: only the alert message ever shows, never a "being viewed" bar
        self.notice.todo.put(("bar", ""))

    # ---- sending

    async def send(self, kind, data):
        ws, session = self.ws, self.session
        if ws is None or session is None or ws.closed:
            raise ConnectionError("phone not connected")
        await ws.send_bytes(session.seal(kind, data))

    async def tell(self, **d):
        await self.send(wire.JSON, json.dumps(d, ensure_ascii=False).encode())

    # ---- connection

    async def run(self):
        pause = 1
        while True:
            try:
                async with aiohttp.ClientSession() as http:
                    async with http.ws_connect(RELAY, ssl=PIN, heartbeat=25, max_msg_size=2**21) as ws:
                        self.ws = ws
                        self.private = X25519PrivateKey.generate()  # fresh each time, so an old link can't be repeated
                        await ws.send_str(json.dumps({"role": "pc", "token": wire.room_token(self.key), "offer": {
                            "name": self.config["name"], "pub": self.private.public_key().public_bytes_raw().hex()}}))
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
            for f in self.waiting.values():
                if not f.done():
                    f.set_exception(ConnectionError("connection lost"))
            self.waiting.clear()
            await asyncio.sleep(pause)
            pause = min(pause * 2, 60)

    def phone_gone(self):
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
            if "link" in d:  # the iPhone adds this PC: switch to the key only the two of them know
                self.key = wire.link_key(self.private, bytes.fromhex(d["link"]["pub"]), bytes.fromhex(d["link"]["sig"]), OWNER)
                self.config["key"] = base64.b64encode(self.key).decode()
                self.linked()
                await self.ws.close()
                return
            for item in d.get("mail", []):
                self.spawn(self.open_mail(item))
            if "ai_reply" in d and d.get("id") in self.waiting:
                self.waiting.pop(d["id"]).set_result(d["ai_reply"])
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
            if not self.config["paired"]:
                self.linked()
            d = json.loads(data)
            if d["do"] == "touch":  # in order, no waiting
                if self.status["control"]:
                    control.touch(d, self.view)
            elif d["do"] == "got":
                self.acks.release()
            elif d["do"] == "answer":
                f = self.waiting.pop(d["q"], None)
                if f and not f.done():
                    f.set_result(d["yes"] is True)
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
            return {"name": self.config["name"], "volume": await thread(control.volume), "ai": self.status["ai"]}
        if do == "volume":
            return {"volume": await thread(control.volume, d.get("level"), d.get("mute"))}
        if do == "apps":
            return {"apps": await thread(control.running_apps)}
        if do == "installed":
            return {"installed": await thread(control.installed_apps)}
        if do == "open":
            return await thread(control.open_app, d["app"])
        if do == "close":
            return await thread(control.close_app, d["pid"], d["started"], d.get("force") is True)
        if do == "run":
            code, out = await thread(control.powershell, str(d["command"]))
            return {"code": code, "out": out}
        if do == "watch":
            if self.screen:
                self.screen.cancel()
                self.screen = None
            self.status.update(watching=d["on"] is True, control=d["on"] is True and d.get("control") is True)
            self.show_status()
            if d["on"] is not True:
                return None
            views = await thread(control.screens)
            n = d.get("screen", 1)
            self.view = views[n if n in range(len(views)) else 0]
            if self.screen:  # asked twice while we looked
                self.screen.cancel()
            if self.status["watching"]:
                self.screen = self.spawn(self.stream(self.view))
            return {"screens": len(views) - 1}
        if do == "ai":
            return {"say": await self.ask_ai(str(d["text"]))}
        if do == "ai_stop":
            if self.ai_task:
                self.ai_task.cancel()
            return None
        raise ValueError("unknown request")

    # ---- screen: at most two pictures on their way, so a slow phone gets fewer pictures instead of old ones

    async def stream(self, view):
        self.acks = asyncio.Semaphore(2)
        last = None
        loop = asyncio.get_running_loop()
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(1) as one:  # mss wants to stay in one thread
            sct = await loop.run_in_executor(one, mss.mss)
            try:
                while True:
                    began = time.monotonic()
                    picture, last = await loop.run_in_executor(one, control.grab, sct, last, view, 1920 if view["width"] * view["height"] > 4_000_000 else 1440)
                    if picture:
                        await self.acks.acquire()
                        await self.send(wire.SCREEN, picture)
                    await asyncio.sleep(max(0.01, 0.08 - (time.monotonic() - began)))
            except (ConnectionError, RuntimeError):
                pass
            finally:
                one.submit(sct.close)

    # ---- AI

    async def wait_for(self, name, timeout, send):
        f = self.waiting[name] = asyncio.get_running_loop().create_future()
        try:
            await send
            return await asyncio.wait_for(f, timeout)
        finally:
            self.waiting.pop(name, None)

    async def ask_model(self, body):
        name = os.urandom(6).hex()
        return await self.wait_for(name, 130, self.ws.send_str(json.dumps({"ai": body, "id": name})))

    async def ask_owner(self, question):
        name = os.urandom(6).hex()
        try:
            return await self.wait_for(name, 120, self.tell(ask=question, q=name))
        except (ConnectionError, asyncio.TimeoutError, RuntimeError):
            return False  # nobody said yes

    async def ask_ai(self, text):
        if self.status["ai"]:
            return "I'm still working on the last thing."

        async def say(line):
            try:
                await self.tell(step=line)
            except (ConnectionError, RuntimeError):
                pass
        self.status["ai"] = True
        self.show_status()
        history = self.history[:]
        try:
            self.ai_task = asyncio.create_task(ai.run(text, history, self.config["name"], self.ask_model,
                                                      self.ask_owner, say, asyncio.to_thread))
            answer = await self.ai_task
            # keep whole conversations turns only: start at a message of the owner
            keep = history[-30:]
            while keep and keep[0].get("role") != "user":
                keep.pop(0)
            self.history = keep
            return answer
        except asyncio.CancelledError:
            return "Stopped."
        except (ConnectionError, asyncio.TimeoutError):
            return "The AI could not be reached. Try again."
        finally:
            self.ai_task = None
            self.status["ai"] = False
            self.show_status()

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
        elif d["type"] == "ai":
            await self.report(say=await self.ask_ai(str(d["text"])))

    async def report(self, **d):
        try:
            await self.tell(**d)
        except (ConnectionError, RuntimeError):
            pass


def main():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    name = "PCAlertAgent" + ("" if "PCALERT_DATA" not in os.environ else "Test")
    mutex = k.CreateMutexW(None, False, name)  # noqa: F841  kept until exit
    if ctypes.get_last_error() == 183:
        return
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # real pixels on every screen, also with different zoom levels
    config = load_config()
    alert.use(DATA)
    notice = Notice()
    notice.start()
    if not config["paired"]:
        notice.todo.put(("hello", True))
    asyncio.run(Agent(config, notice).run())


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
