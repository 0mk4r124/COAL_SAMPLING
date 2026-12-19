"""
CAM_CAPYURE_TEST.py  —  Vikram site
──────────────────────────────────────────────────────────────────────────────
Independent debug capture for ONE camera (CAM1 / CAM2 / CAM3 / CAM4), with
start / stop at any time. Default camera: CAM4 (192.168.0.104).

Saves images to   <BASE_FILE_PATH>/DEBUG_TEST/<CAM>/<session_timestamp>/
(a new folder every time you start).

Independent of the running system:
  * Opens its OWN RTSP connection to the camera (CP Plus) and sends nothing on
    manager/camera, so it can't steal or drop a MAIN_MANAGER command.
    CAM_CAPTURE / MAIN_MANAGER can be running or stopped.
  * RTSP paths are tried in the same order as CAM_CAPTURE.py's
    RTSP_PATH_TEMPLATES (/video/live first, then /cam/realmonitor, ...).
  * Own MQTT topics per camera:  debug/cam4_test  (control)
                                 debug/cam4_test/status
    so you can run one copy per camera at the same time.

Put it anywhere inside the project (SCRIPTS/, TEST/, ...): it finds SCRIPTS/
(for DEPENDANT/) on its own.

1) Start the tool (leave this terminal open):
       python3 TEST/camcapturetest.py                  # CAM4, waits idle
       python3 TEST/camcapturetest.py --cam CAM2       # CAM2 instead
       python3 TEST/camcapturetest.py --autostart      # starts capturing straight away
   then type:   s = start   p = stop   q = quit

2) Or control a running tool from another terminal (same --cam):
       python3 TEST/camcapturetest.py start             # CAM4, 1 image per second
       python3 TEST/camcapturetest.py start -i 0.5      # 2 images per second
       python3 TEST/camcapturetest.py stop
       python3 TEST/camcapturetest.py stop --cam CAM2

Safety: each session auto-stops after --max-minutes (default 60).
DEBUG_TEST is not cleaned automatically.
──────────────────────────────────────────────────────────────────────────────
"""

import os

# Must be set before cv2 is imported: RTSP over TCP (UDP smears 8MP frames).
RTSP_TIMEOUT_US = 8_000_000
FFMPEG_OPTION_VARIANTS = (
    f"rtsp_transport;tcp|stimeout;{RTSP_TIMEOUT_US}",   # ffmpeg < 5
    f"rtsp_transport;tcp|timeout;{RTSP_TIMEOUT_US}",    # ffmpeg >= 5
    "rtsp_transport;tcp",
)
os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = FFMPEG_OPTION_VARIANTS[0]

import sys
import json
import time
import argparse
import threading
import traceback
from datetime import datetime
from urllib.parse import quote

# ── Vikram cameras — hardcoded; env vars <CAM>_IP / _USER / _PASSWORD / _CHANNEL override ──
CAM_IPS = {
    "CAM1": "192.168.0.101",
    "CAM2": "192.168.0.102",
    "CAM3": "192.168.0.103",
    "CAM4": "192.168.0.104",     # new camera
}
DEFAULT_CAM   = "CAM4"
CAM_USER      = "admin"
CAM_PASSWORD  = "Insightzz@123"
RTSP_PORT     = int(os.environ.get("RTSP_PORT", "554"))


def cam_config(name: str) -> dict:
    return {
        "name":     name,
        "ip":       os.environ.get(f"{name}_IP", CAM_IPS[name]),
        "user":     os.environ.get(f"{name}_USER", CAM_USER),
        "password": os.environ.get(f"{name}_PASSWORD", CAM_PASSWORD),
        "channel":  int(os.environ.get(f"{name}_CHANNEL", "1")),
    }


def ctrl_topic(name: str) -> str:
    return f"debug/{name.lower()}_test"

# Same order as CAM_CAPTURE.py RTSP_PATH_TEMPLATES (CP Plus firmware variants)
RTSP_PATH_TEMPLATES = (
    "/video/live?channel={ch}&subtype={st}",
    "/cam/realmonitor?channel={ch}&subtype={st}",
    "/Streaming/Channels/{ch}0{st_hik}",
    "/h264/ch{ch}/main/av_stream",
)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def find_scripts_dir() -> str:
    """Locate the project's SCRIPTS folder (holds DEPENDANT/) from SCRIPTS/, TEST/, etc."""
    candidates = []
    if os.environ.get("BASE_FILE_PATH"):
        candidates.append(os.path.join(os.environ["BASE_FILE_PATH"], "SCRIPTS"))
    candidates.append(SCRIPT_DIR)
    d = SCRIPT_DIR
    for _ in range(4):
        candidates.append(os.path.join(d, "SCRIPTS"))
        d = os.path.dirname(d)
    for c in candidates:
        if os.path.isdir(os.path.join(c, "DEPENDANT")):
            return os.path.abspath(c)
    return SCRIPT_DIR


SCRIPTS_DIR = find_scripts_dir()
for _p in (SCRIPT_DIR, SCRIPTS_DIR):            # SCRIPTS_DIR ends up first
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)

from DEPENDANT.MQTT import MQTT
from DEPENDANT.LOGGING import initializeLogger

# ── Paths ────────────────────────────────────────────────────────────────────
BASE_FILE_PATH  = os.path.abspath(os.environ.get("BASE_FILE_PATH", os.path.dirname(SCRIPTS_DIR)))
DEBUG_TEST_PATH = os.path.join(BASE_FILE_PATH, "DEBUG_TEST")          # + /<CAM>/<session>
LOGS_PATH       = os.path.join(BASE_FILE_PATH, "DEBUG", "LOGS") + os.sep

DEFAULT_INTERVAL    = 1.0     # seconds between saved images
DEFAULT_MAX_MINUTES = 60.0    # auto-stop a session after this long
MAX_FRAME_AGE       = 3.0     # don't save a frame older than this (stream stalled)
RECONNECT_DELAY     = 3.0
MIN_INTERVAL        = 0.1
JPEG_QUALITY        = 95

os.makedirs(LOGS_PATH, exist_ok=True)
logger = initializeLogger("CAM_DEBUG_TEST", LOGS_PATH=LOGS_PATH)
TAG = "[CAM_TEST]"      # set to e.g. [CAM4_TEST] in main()


def log_info(msg: str):
    print(f"{TAG} {msg}")
    logger.info(msg)


def log_warn(msg: str):
    print(f"{TAG} WARNING: {msg}")
    logger.warning(msg)


def log_error(msg: str):
    print(f"{TAG} ERROR: {msg}")
    logger.error(msg)


# ── RTSP reader (own connection, keeps only the newest frame) ────────────────

class CamRtsp:
    """
    One RTSP connection with a reader thread that always holds the newest frame
    (reading a 20 fps stream on a 1 s timer would otherwise return frames that
    are seconds old). Probes RTSP paths on first connect and remembers the one
    that works.
    """

    def __init__(self, name, ip, user, password, channel=1, substream=False):
        import cv2
        self.cv2 = cv2
        self.name = name
        self.ip, self.user, self.password = ip, user, password
        self.channel = channel
        self.subtype = 1 if substream else 0

        self._template = None
        self._cap = None
        self._lock = threading.Lock()
        self._frame, self._seq, self._ts = None, 0, 0.0
        self._stop = threading.Event()
        self._thread = None

    def _url(self, template, mask=False):
        pw = "***" if mask else quote(self.password, safe="")   # '@' must be encoded
        path = template.format(ch=self.channel, st=self.subtype,
                               st_hik=2 if self.subtype else 1)
        return f"rtsp://{quote(self.user, safe='')}:{pw}@{self.ip}:{RTSP_PORT}{path}"

    def _try_open(self, template):
        for opts in FFMPEG_OPTION_VARIANTS:
            os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = opts
            cap = self.cv2.VideoCapture(self._url(template), self.cv2.CAP_FFMPEG)
            if cap.isOpened():
                ok, _ = cap.read()
                if ok:
                    try:
                        cap.set(self.cv2.CAP_PROP_BUFFERSIZE, 1)
                    except Exception:
                        pass
                    return cap
            cap.release()
        return None

    def _open(self):
        templates = [self._template] if self._template else list(RTSP_PATH_TEMPLATES)
        for t in templates:
            cap = self._try_open(t)
            if cap is not None:
                if self._template != t:
                    self._template = t
                log_info(f"{self.name} connected: {self._url(t, mask=True)}")
                return cap
        if self._template:
            log_warn(f"{self.name} path that worked before failed - will try all paths again")
            self._template = None
        else:
            log_warn(f"{self.name}: no RTSP path worked on {self.ip} (check IP / password / camera)")
        return None

    def _reader(self):
        fails = 0
        while not self._stop.is_set():
            if self._cap is None:
                self._cap = self._open()
                if self._cap is None:
                    self._stop.wait(RECONNECT_DELAY)
                    continue
                fails = 0
            try:
                ok, frame = self._cap.read()
            except Exception:
                ok, frame = False, None
            if not ok or frame is None:
                fails += 1
                if fails >= 10:
                    log_warn(f"{self.name} stream lost - reconnecting")
                    self._release()
                    self._stop.wait(RECONNECT_DELAY)
                    fails = 0
                else:
                    self._stop.wait(0.05)
                continue
            fails = 0
            with self._lock:
                self._frame, self._ts = frame, time.time()
                self._seq += 1
        self._release()

    def _release(self):
        if self._cap is not None:
            try:
                self._cap.release()
            except Exception:
                pass
            self._cap = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._reader, name=f"rtsp-{self.name}", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        self._thread = None
        with self._lock:
            self._frame, self._ts = None, 0.0

    def latest(self):
        """(frame, seq) of the newest frame, or (None, seq) if stale/missing."""
        with self._lock:
            if self._frame is None or time.time() - self._ts > MAX_FRAME_AGE:
                return None, self._seq
            return self._frame.copy(), self._seq


# ── Capture tool ─────────────────────────────────────────────────────────────

class CamDebugCapture:

    def __init__(self, cam_name, broker, port, flip, substream, max_minutes):
        self.cfg = cam_config(cam_name)
        self.name = cam_name
        self.flip = flip
        self.max_minutes = max_minutes
        self.save_root = os.path.join(DEBUG_TEST_PATH, cam_name)
        self.topic_ctrl = ctrl_topic(cam_name)
        self.topic_status = self.topic_ctrl + "/status"

        self.cam = CamRtsp(cam_name, self.cfg["ip"], self.cfg["user"], self.cfg["password"],
                           self.cfg["channel"], substream)
        self.cv2 = self.cam.cv2

        self.mqtt = MQTT(f"{cam_name}_DEBUG_TEST", broker=broker, port=port)
        self.mqtt.subscribe(self.topic_ctrl)

        self._lock     = threading.Lock()
        self._stop_evt = None
        self._thread   = None
        self._quit     = threading.Event()

    def _status(self, **kw):
        try:
            self.mqtt.publish(self.topic_status, {"cam": self.name, **kw, "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        except Exception:
            pass

    def is_running(self):
        return self._thread is not None and self._thread.is_alive()

    # ── start / stop ────────────────────────────────────────────────────────
    def start(self, interval=DEFAULT_INTERVAL, max_minutes=None):
        with self._lock:
            if self.is_running():
                log_warn("Already capturing - stop first")
                return
            interval    = max(MIN_INTERVAL, float(interval))
            max_minutes = float(max_minutes or self.max_minutes)
            session_dir = os.path.join(self.save_root, datetime.now().strftime("%Y%m%d_%H%M%S"))
            os.makedirs(session_dir, exist_ok=True)

            self._stop_evt = threading.Event()
            self._thread = threading.Thread(
                target=self._capture_loop,
                args=(session_dir, interval, max_minutes, self._stop_evt),
                name=f"{self.name}DebugCapture", daemon=True,
            )
            self._thread.start()

    def stop(self):
        with self._lock:
            if not self.is_running():
                log_info("Not capturing")
                return
            self._stop_evt.set()
            thread = self._thread
        thread.join(timeout=15)

    # ── capture loop ────────────────────────────────────────────────────────
    def _capture_loop(self, session_dir, interval, max_minutes, stop_evt):
        log_info(f"START -> {session_dir}  (every {interval}s, auto-stop {max_minutes:.0f} min)")
        self._status(state="started", folder=session_dir, interval=interval)
        self.cam.start()                       # connect only while capturing

        started = time.time()
        saved = missed = 0
        last_seq = -1
        last_warn = 0.0

        try:
            while not stop_evt.is_set():
                if time.time() - started > max_minutes * 60:
                    log_warn(f"Auto-stop after {max_minutes:.0f} min")
                    break

                t0 = time.time()
                img, seq = self.cam.latest()

                if img is not None and seq != last_seq:
                    last_seq = seq
                    if self.flip:
                        img = self.cv2.flip(img, 1)
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
                    path  = os.path.join(session_dir, f"{self.name}_{stamp}_{saved + 1:05d}.jpg")
                    if self.cv2.imwrite(path, img, [self.cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY]):
                        saved += 1
                        print(f"{TAG} saved {saved}: {os.path.basename(path)}")
                        logger.debug(f"saved {path}")
                    else:
                        log_warn(f"imwrite failed: {path}")
                else:
                    missed += 1
                    if time.time() - last_warn > 5:          # don't flood while connecting
                        log_info(f"waiting for {self.name} frames ...")
                        last_warn = time.time()

                stop_evt.wait(max(0.0, interval - (time.time() - t0)))

        except Exception as e:
            log_error(f"capture loop error: {e}\n{traceback.format_exc()}")
        finally:
            self.cam.stop()
            mins = (time.time() - started) / 60
            log_info(f"STOP  -> {saved} saved in {mins:.1f} min  ({session_dir})")
            self._status(state="stopped", folder=session_dir, saved=saved, missed=missed)

    # ── control ─────────────────────────────────────────────────────────────
    def _handle(self, msg):
        action = str(msg.get("action", "")).lower()
        if action == "start":
            self.start(msg.get("interval", DEFAULT_INTERVAL), msg.get("max_minutes"))
        elif action == "stop":
            self.stop()
        elif action == "status":
            self._status(state="capturing" if self.is_running() else "idle")
        elif action == "quit":
            self._quit.set()
        else:
            log_warn(f"Unknown command: {msg}")

    def _keyboard_loop(self):
        """s = start, p = stop, q = quit. Ends quietly if there is no terminal."""
        while not self._quit.is_set():
            try:
                key = input().strip().lower()
            except (EOFError, OSError):
                return
            if key in ("s", "start"):
                self.start()
            elif key in ("p", "stop"):
                self.stop()
            elif key in ("q", "quit", "exit"):
                self._quit.set()
            elif key:
                print(f"{TAG} keys: s = start, p = stop, q = quit")

    def run(self, autostart, interval):
        log_info(f"Ready. {self.name} = {self.cfg['ip']}  ->  {self.save_root}")
        log_info(f"Type s = start, p = stop, q = quit   (or MQTT '{self.topic_ctrl}')")
        self._status(state="idle")

        threading.Thread(target=self._keyboard_loop, name="Keyboard", daemon=True).start()
        if autostart:
            self.start(interval)

        try:
            while not self._quit.is_set():
                msg = self.mqtt.pop(self.topic_ctrl)
                if msg:
                    self._handle(msg)
                else:
                    time.sleep(0.1)
        except KeyboardInterrupt:
            print()
        finally:
            self.stop()
            self._status(state="exited")
            log_info("Exited")
            try:
                self.mqtt.client.loop_stop()
                self.mqtt.client.disconnect()
            except Exception:
                pass


# ── CLI ──────────────────────────────────────────────────────────────────────

def send_command(cam_name, broker, port, payload):
    """Publish one control message to a running tool, then exit."""
    topic = ctrl_topic(cam_name)
    m = MQTT(f"{cam_name}_DEBUG_CTRL", broker=broker, port=port)
    time.sleep(0.5)
    m.publish(topic, payload)
    time.sleep(0.5)
    print(f"{TAG} sent {json.dumps(payload)} -> {topic}")
    m.client.loop_stop()
    m.client.disconnect()


def main():
    global TAG
    p = argparse.ArgumentParser(description="Independent camera debug capture (start/stop any time)")
    p.add_argument("command", nargs="?", choices=["run", "start", "stop", "quit"], default="run",
                   help="run = start the tool (default); start/stop/quit = control a running tool")
    p.add_argument("-c", "--cam", default=DEFAULT_CAM, type=str.upper, choices=sorted(CAM_IPS),
                   help=f"camera to capture, default {DEFAULT_CAM}")
    p.add_argument("-i", "--interval", type=float, default=DEFAULT_INTERVAL,
                   help=f"seconds between images, default {DEFAULT_INTERVAL}")
    p.add_argument("--max-minutes", type=float, default=DEFAULT_MAX_MINUTES,
                   help=f"auto-stop a session after N minutes, default {DEFAULT_MAX_MINUTES:.0f}")
    p.add_argument("--autostart", action="store_true", help="start capturing as soon as the tool runs")
    p.add_argument("--flip", action="store_true",
                   help="mirror images left-right (off by default, like Vikram CAM_CAPTURE)")
    p.add_argument("--substream", action="store_true", help="use the low-res sub stream")
    p.add_argument("--broker", default="127.0.0.1", help="MQTT broker, default 127.0.0.1")
    p.add_argument("--port", type=int, default=1883, help="MQTT port, default 1883")
    a = p.parse_args()
    TAG = f"[{a.cam}_TEST]"

    if a.command == "start":
        send_command(a.cam, a.broker, a.port, {"action": "start", "interval": a.interval,
                                               "max_minutes": a.max_minutes})
    elif a.command in ("stop", "quit"):
        send_command(a.cam, a.broker, a.port, {"action": a.command})
    else:
        CamDebugCapture(a.cam, a.broker, a.port, flip=a.flip, substream=a.substream,
                        max_minutes=a.max_minutes).run(a.autostart, a.interval)


if __name__ == "__main__":
    main()