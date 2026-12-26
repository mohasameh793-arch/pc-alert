"""The PC's screen as live H.264 video: only what changed is sent, so it stays smooth on a slow line.
Needs PyAV; without it, or when Windows refuses, pcalert.py keeps sending single pictures."""
import ctypes
import gc
import time
from ctypes import wintypes
from fractions import Fraction

import av
import mss
from av.filter import Graph

FPS = 60
ENCODERS = [  # graphics cards first, then the processor
    ("h264_nvenc", {"preset": "p3", "tune": "ull", "rc": "vbr", "zerolatency": "1", "delay": "0", "forced-idr": "1"}),
    ("h264_amf", {"usage": "ultralowlatency", "rc": "vbr_latency", "forced_idr": "1", "header_insertion_mode": "idr"}),
    ("h264_qsv", {"preset": "veryfast", "async_depth": "1", "low_delay_brc": "1", "forced_idr": "1"}),
    ("libx264", {"preset": "ultrafast", "tune": "zerolatency", "forced-idr": "1"}),
]


class Desc(ctypes.Structure):
    _fields_ = [("name", wintypes.WCHAR * 32), ("rect", wintypes.RECT), ("attached", wintypes.BOOL), ("rotation", wintypes.DWORD),
                ("monitor", wintypes.HANDLE)]


def _call(obj, slot, *args):
    """One COM method by its place in the table (DXGI has no ready-made Python wrapper)."""
    table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *[type(a) for a in args])(table[slot])(obj, *args)


def output_for(view):
    """Which screen of the main graphics card this is, or None (it is on another card)."""
    iid = (ctypes.c_ubyte * 16).from_buffer_copy(bytes.fromhex("78ae0a77 6ff2 ba4d a829 253c83d1b387".replace(" ", "")))
    factory, card = ctypes.c_void_p(), ctypes.c_void_p()
    if ctypes.windll.dxgi.CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(factory)):
        return None
    try:
        if _call(factory, 7, wintypes.UINT(0), ctypes.pointer(card)):
            return None
        found, n = None, 0
        while found is None:
            out = ctypes.c_void_p()
            if _call(card, 7, wintypes.UINT(n), ctypes.pointer(out)):
                break
            d = Desc()
            _call(out, 7, ctypes.pointer(d))
            _call(out, 2)
            r = d.rect
            if (r.left, r.top, r.right - r.left, r.bottom - r.top) == (view["left"], view["top"], view["width"], view["height"]) and d.rotation <= 1:
                found = n
            n += 1
        return found
    finally:
        for o in (card, factory):
            if o:
                _call(o, 2)


class Video:
    """Everything here must stay in one thread. next() gives one compressed frame; it paces itself."""

    def __init__(self, view, width, bitrate, each=()):
        """each: the single screens inside this view, when it shows all of them together."""
        self.view, self.bitrate = view, bitrate
        w = min(width, view["width"])
        self.w, self.h = w // 2 * 2, round(view["height"] * w / view["width"]) // 2 * 2
        self.parts = [(output_for(v), v) for v in (each or [view])]
        self.fps = FPS if len(self.parts) == 1 else FPS // 2
        self.n, self.want_key, self.last, self.graphs, self.retry, self.due = 0, True, None, [], 0, 0
        self.sct = mss.mss()
        self.coder = self._coder()
        self._open()

    def _coder(self):
        why = None
        for name, options in ENCODERS:
            if name not in av.codec.codecs_available:
                continue
            c = av.CodecContext.create(name, "w")
            c.width, c.height, c.pix_fmt = self.w, self.h, "yuv420p"
            c.time_base, c.framerate, c.gop_size, c.max_b_frames = Fraction(1, self.fps), self.fps, 1_000_000, 0
            c.bit_rate = self.bitrate
            c.options = {**options, "maxrate": str(self.bitrate), "bufsize": str(self.bitrate // 8)}
            try:
                if name == "h264_qsv":
                    c.pix_fmt = "nv12"
                c.open()
                return c
            except (av.FFmpegError, ValueError) as e:
                why = e
        raise RuntimeError("no video encoder: %s" % why)

    # ---- the picture: straight from the graphics card with the mouse pointer; if Windows says no, plain screenshots

    def _place(self, v):
        k = self.w / self.view["width"]
        return [round(n * k) // 2 * 2 for n in (v["left"] - self.view["left"], v["top"] - self.view["top"], v["width"], v["height"])]

    def _open(self):
        self._release()
        self.retry = time.monotonic() + 3
        if any(n is None for n, _ in self.parts):
            return
        try:
            for n, v in self.parts:
                _, _, w, h = self._place(v)
                g = Graph()
                steps = [g.add("ddagrab", "output_idx=%d:framerate=%d:draw_mouse=1" % (n, self.fps)), g.add("hwdownload"), g.add("format", "bgra"),
                         g.add("scale", "%d:%d:flags=bilinear" % (w, h)), g.add("format", "yuv420p"), g.add("buffersink")]
                for a, b in zip(steps, steps[1:]):
                    a.link_to(b)
                g.configure()
                self.graphs.append(g)
        except av.FFmpegError:
            self._release()

    def _release(self):
        """Windows allows one reader per screen, and a graph is only really gone after the garbage collector."""
        self.graphs = []
        gc.collect()

    def _frame(self):
        if not self.graphs and time.monotonic() > self.retry:
            self._open()
        if self.graphs:
            try:
                got = [g.pull() for g in self.graphs]
                return got[0] if len(got) == 1 else self._together(got)
            except av.FFmpegError:  # the screen changed, was locked, or a game took it: try again in a moment
                self._release()
        time.sleep(max(0, self.due - time.monotonic()))
        self.due = time.monotonic() + 1 / self.fps
        shot = self.sct.grab(self.view)
        frame = av.VideoFrame(shot.width, shot.height, "bgra")
        line, row = frame.planes[0].line_size, shot.width * 4
        frame.planes[0].update(bytes(shot.raw) if line == row else b"".join(bytes(shot.raw[i:i + row]).ljust(line, b"\0") for i in range(0, len(shot.raw), row)))
        return frame.reformat(self.w, self.h, "yuv420p")

    def _together(self, frames):
        whole = av.VideoFrame(self.w, self.h, "yuv420p")
        for i, plane in enumerate(whole.planes):
            plane.update(bytes([128 if i else 16]) * plane.buffer_size)
            to, half = memoryview(plane).cast("B"), 2 if i else 1
            for (_, v), f in zip(self.parts, frames):
                x, y, w, h = (n // half for n in self._place(v))
                src = f.planes[i]
                data, a, b = memoryview(src).cast("B"), src.line_size, plane.line_size
                w, h = min(w, self.w // half - x), min(h, self.h // half - y)
                for r in range(h):
                    to[(y + r) * b + x:(y + r) * b + x + w] = data[r * a:r * a + w]
        return whole

    def next(self):
        """(full picture?, bytes)"""
        try:
            self.last = self._frame()
        except mss.ScreenShotError:  # a locked screen can't be read: keep showing the last picture
            if self.last is None:
                raise
        frame = self.last
        if self.coder.pix_fmt != "yuv420p":
            frame = frame.reformat(format=self.coder.pix_fmt)
        frame.pts, frame.time_base = self.n, Fraction(1, self.fps)
        kinds = av.video.frame.PictureType
        frame.pict_type = kinds.I if self.want_key else kinds.NONE
        self.want_key = False
        self.n += 1
        packets = self.coder.encode(frame)
        return any(p.is_keyframe for p in packets), b"".join(bytes(p) for p in packets)

    def close(self):
        self.coder = self.last = None
        self._release()
        self.sct.close()


if __name__ == "__main__":
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
    import control
    every, *each = control.screens()

    def check(name, view, width, parts=(), n=60, card=True):
        x = Video(view, width, 6_000_000, parts)
        t, got = time.perf_counter(), []
        for i in range(n):
            x.want_key = x.want_key or i == n // 2
            got.append(x.next())
        t = time.perf_counter() - t
        keys = [i for i, (k, _) in enumerate(got) if k]
        print("%s: %dx%d %s %s %.0f fps, keys at %s, first %d KB, middle %.1f KB" % (name, x.w, x.h, x.coder.codec.name, "card" if x.graphs else "screenshots", n / t,
              keys, len(got[0][1]) // 1024, sorted(len(b) for _, b in got)[n // 2] / 1024))
        assert keys == [0, n // 2] and all(b for _, b in got) and bool(x.graphs) == card
        d = av.CodecContext.create("h264", "r")  # the second full picture must be enough to start from
        shown = [f for _, b in got[n // 2:] for f in d.decode(av.Packet(b))]
        assert shown and (shown[0].width, shown[0].height) == (x.w, x.h)
        x.close()
        return shown[-1]

    for i, v in enumerate(each):
        check("screen %d" % (i + 1), v, 1600)
        check("screen %d, reopened" % (i + 1), v, 2560)
    if len(each) > 1:
        check("all", every, 2560, each).to_image().save("together.png") if "--save" in __import__("sys").argv else check("all", every, 2560, each)
    ENCODERS[:] = [e for e in ENCODERS if e[0] == "libx264"]
    check("processor only", each[0], 1600)
    output_for = lambda v: None
    check("screenshots only", each[0], 1600, n=30, card=False)
