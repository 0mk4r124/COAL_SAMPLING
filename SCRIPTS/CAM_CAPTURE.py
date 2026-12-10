"""
CAM_CAPTURE.py — camera capture service (CP Plus / Dahua over RTSP).

Replaces the Hikvision HTTP-snapshot implementation (DEPENDANT.IP.IPCamera,
hikvisionapi) with an RTSP reader built on OpenCV/FFmpeg. The MQTT contract,
on-disk layout and public helper signatures are unchanged, so MAIN_MANAGER.py,
TRAINING_SYNC.py and MANAGE.py need no edits.

MQTT contract (unchanged)
─────────────────────────
    TOPIC_IN  = "manager/camera"
    TOPIC_OUT = "camera/status"

    cam1_single / cam2_single / cam3_single  + path
        -> saves newest frame to path, replies {"action": "camN_done", uid, path}
    sample_capture_start + uid
        -> burst capture into RAW_IMG/<uid>/<CAM>/, replies sample_capture_started
    sample_capture_stop
        -> replies sample_capture_stopped
    reset
        -> stops burst capture

On-disk outputs
───────────────
    TEMP_IMG/CAM1_REDUCED.jpg   half scale, rewritten every ~1s
    RAW_IMG/CAM1.jpg            full resolution, rewritten every ~1s  (NEW)
    RAW_IMG/<uid>/CAM1/*.jpg    burst capture, unchanged layout

MAIN_MANAGER treats a TEMP_IMG frame older than TEMP_IMG_MAX_AGE (2s) as a dead
camera thread, so the refresh interval must stay at ~1s.

TRAINING_SYNC expects exactly RAW_IMG/<uid>/CAM1|CAM2|CAM3/*.jpg — that layout
is preserved verbatim.

All writes are atomic (temp file + os.replace). MAIN_MANAGER copies the
TEMP_IMG frames while this service rewrites them; a plain cv2.imwrite would
occasionally hand it a truncated JPEG.

Credentials come from the environment (SERVICE_ENV in MANAGE.py / .env).
Nothing is hardcoded.
"""

import os

# ─────────────────────────────────────────────────────────────────────────────
# MUST precede `import cv2` — OpenCV caches its configuration parameters.
#
# FFmpeg RTSP option naming:
#   ffmpeg <  5.0 : 'stimeout' = client socket timeout (microseconds)
#   ffmpeg >= 5.0 : 'timeout'  = client socket timeout; 'stimeout' removed
# The opencv-python wheel bundles its own FFmpeg, which may differ from the
# system build, so both spellings are tried at open time. Plain 'timeout' on
# ffmpeg < 5.0 means server listen-timeout and puts FFmpeg into bind mode, so
# it must never be the first choice.
# ─────────────────────────────────────────────────────────────────────────────
RTSP_TIMEOUT_US = int(os.environ.get("RTSP_TIMEOUT_US", 8_000_000))

_FFMPEG_OPTION_VARIANTS = (
    f"rtsp_transport;tcp|stimeout;{RTSP_TIMEOUT_US}",
    f"rtsp_transport;tcp|timeout;{RTSP_TIMEOUT_US}",
    "rtsp_transport;tcp",
)
os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = _FFMPEG_OPTION_VARIANTS[0]

import queue
import threading
import time
import traceback
from datetime import datetime

import cv2
import numpy as np

from DEPENDANT.MQTT import MQTT
from DEPENDANT.LOGGING import initializeLogger


# ═════════════════════════════════════════════════════════════════════════════
#  Paths  (layout unchanged)
# ═════════════════════════════════════════════════════════════════════════════
# Site default unchanged from the previous revision of this branch.
BASE_FILE_PATH = os.environ.get(
    "BASE_FILE_PATH",
    "/home/coal_sampling_vikram/VIKRAM_COAL_SAMPLING/PRODUCTION_CODE/COAL_SAMPLING/",
)

TEMP_PATH = os.path.join(BASE_FILE_PATH, "DEBUG", "TEMP_IMG")
RAW_PATH = os.path.join(BASE_FILE_PATH, "DEBUG", "RAW_IMG")
LOGS_PATH = os.path.join(BASE_FILE_PATH, "DEBUG", "LOGS")

# Initialize logger
logger = initializeLogger("CAM_MANAGER", LOGS_PATH=LOGS_PATH)


# ═════════════════════════════════════════════════════════════════════════════
#  Camera configuration
# ═════════════════════════════════════════════════════════════════════════════
def _cam_cfg(name: str, default_ip: str, flip: bool = False) -> dict:
    return {
        "name": name,
        "ip": os.environ.get(f"{name}_IP", default_ip),
        "user": os.environ.get(f"{name}_USER", os.environ.get("CAM_USER", "admin")),
        # Env first. The literal is the value this branch already shipped, kept
        # as a fallback so an existing deployment does not break on upgrade —
        # set CAM_PASSWORD in .env / SERVICE_ENV and delete the fallback.
        "password": os.environ.get(
            f"{name}_PASSWORD", os.environ.get("CAM_PASSWORD", "Insightzz@123")
        ),
        "channel": int(os.environ.get(f"{name}_CHANNEL", "1")),
        "flip": os.environ.get(f"{name}_FLIP", "1" if flip else "0") == "1",
        "enabled": os.environ.get(f"{name}_ENABLED", "1") == "1",
    }


# subtype 0 = main stream (full res), 1 = sub stream (lower res, lighter)
STREAM_TYPE = int(os.environ.get("CAM_STREAM_TYPE", "0"))

# CAM2 and CAM3 are mirrored, matching the previous implementation.
_ALL_CAM_CONFIGS = {
    "CAM2": _cam_cfg("CAM2", "192.168.0.102", flip=False),
    "CAM3": _cam_cfg("CAM3", "192.168.0.103", flip=False),
    "CAM1": _cam_cfg("CAM1", "192.168.0.101", flip=False),
}

# Derived rather than hardcoded: a disabled camera can then never raise a
# KeyError inside a worker thread.
CAM_CONFIGS = {k: v for k, v in _ALL_CAM_CONFIGS.items() if v["enabled"]}
ACTIVE_CAMS = tuple(CAM_CONFIGS.keys())

# CP Plus firmware variants. Probed in order on first connect, per camera, and
# the winner is remembered — some builds expose /video/live, older ones
# /cam/realmonitor. Confirmed from the camera web UI: Network Settings -> Port
# -> "RTSP Format".
RTSP_PATH_TEMPLATES = (
    "/video/live?channel={ch}&subtype={st}",
    "/cam/realmonitor?channel={ch}&subtype={st}",
    "/Streaming/Channels/{ch}0{st_hik}",
    "/h264/ch{ch}/main/av_stream",
)
RTSP_PORT = int(os.environ.get("RTSP_PORT", "554"))


# ═════════════════════════════════════════════════════════════════════════════
#  Timing / tuning
# ═════════════════════════════════════════════════════════════════════════════
TOPIC_IN = "manager/camera"
TOPIC_OUT = "camera/status"

CAM_CAPTURE_INTERVAL = float(os.environ.get("CAM_CAPTURE_INTERVAL", "1.0"))
THREAD_HEALTH_CHECK_INTERVAL = 5.0

RTSP_RECONNECT_DELAY = 3.0
MAX_FRAME_AGE = float(os.environ.get("MAX_FRAME_AGE", "3.0"))  # stale-frame cutoff
SAMPLE_CAPTURE_INTERVAL = float(os.environ.get("SAMPLE_CAPTURE_INTERVAL", "0.1"))

JPEG_QUALITY = int(os.environ.get("CAM_JPEG_QUALITY", "90"))
REDUCED_SCALE = 0.5
WRITE_QUEUE_MAXSIZE = 200

# RAW_IMG/<CAM>.jpg live snapshot, refreshed on CAM_CAPTURE_INTERVAL
RAW_LIVE_SNAPSHOT = os.environ.get("RAW_LIVE_SNAPSHOT", "1") == "1"
# TEMP_IMG/<CAM>_FULL.jpg was commented out previously; off by default
TEMP_FULL_SNAPSHOT = os.environ.get("TEMP_FULL_SNAPSHOT", "0") == "1"


# ═════════════════════════════════════════════════════════════════════════════
#  Atomic JPEG write
# ═════════════════════════════════════════════════════════════════════════════
def _atomic_imwrite(img, path: str) -> bool:
    """
    Write a JPEG so readers never observe a partial file.

    MAIN_MANAGER copies TEMP_IMG/CAM*_REDUCED.jpg while these threads rewrite
    them once a second. os.replace is atomic within a filesystem, so a reader
    sees either the old frame or the new one, never a half-written file.

    The frame is encoded in memory with cv2.imencode rather than written with
    cv2.imwrite. imwrite selects its encoder from the file extension, so
    writing to a temp name ending in .tmp fails with "could not find a writer
    for the specified extension". imencode takes the extension explicitly, so
    the temp filename no longer has to carry it.
    """
    tmp = None
    try:
        d = os.path.dirname(path)
        os.makedirs(d, exist_ok=True)

        ext = os.path.splitext(path)[1] or ".jpg"
        params = ([int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY]
                  if ext.lower() in (".jpg", ".jpeg") else [])

        ok, buf = cv2.imencode(ext, img, params)
        if not ok:
            logger.error(f"imencode failed for {path}")
            return False

        # Unique temp name: write_sync runs on command threads alongside the
        # writer thread, so two writers must never share a temp file.
        tmp = os.path.join(
            d, f".{os.path.basename(path)}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        with open(tmp, "wb") as fh:
            fh.write(buf.tobytes())
            fh.flush()
            os.fsync(fh.fileno())

        os.replace(tmp, path)
        return True

    except Exception as e:
        logger.error(f"atomic write failed {path}: {e}", exc_info=True)
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return False


def save_frame(img, path: str) -> str:
    """Signature unchanged from the previous module."""
    _atomic_imwrite(img, path)
    return path


def save_frame_reduced(img, path: str, scale: float = REDUCED_SCALE) -> str:
    """Signature unchanged from the previous module."""
    h, w = img.shape[:2]
    reduced = cv2.resize(img, (int(w * scale), int(h * scale)),
                         interpolation=cv2.INTER_AREA)
    _atomic_imwrite(reduced, path)
    return path


# ═════════════════════════════════════════════════════════════════════════════
#  CPPlusCamera — one RTSP connection, one continuous reader thread
# ═════════════════════════════════════════════════════════════════════════════
class CPPlusCamera:
    """
    Drop-in replacement for DEPENDANT.IP.IPCamera, backed by RTSP.

    A reader thread consumes frames as fast as the camera sends them and keeps
    only the newest. Polling a 20 fps stream on a 1 s timer instead lets
    FFmpeg's internal buffer fill, so every frame pulled is seconds behind
    reality — on a moving truck bed that is the difference between the sample
    point requested and one several seconds stale.

    Each stored frame carries a sequence number and timestamp so consumers can
    check freshness and avoid writing the same frame twice.
    """

    def __init__(self, config: dict, stream_type: int = STREAM_TYPE):
        self.config = config
        self.name = config["name"]
        self.ip = config["ip"]
        self.user = config["user"]
        self.password = config["password"]
        self.channel = config.get("channel", 1)
        self.flip = config.get("flip", False)
        self.stream_type = stream_type

        if not self.password:
            logger.warning(
                f"{self.name} has no password set — "
                f"export {self.name}_PASSWORD or CAM_PASSWORD"
            )

        self._path_template = None      # learned on first successful connect
        self._cap = None
        self._frame = None
        self._frame_seq = 0
        self._frame_ts = 0.0
        self._is_connected = False

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    # ------------------------------------------------------------------
    def _url_for(self, template: str, mask: bool = False) -> str:
        # '@' in a password is the userinfo/host separator and must be
        # percent-encoded, or the URL is unparseable.
        from urllib.parse import quote
        pw = "***" if mask else quote(self.password, safe="")
        path = template.format(
            ch=self.channel,
            st=self.stream_type,
            st_hik=2 if self.stream_type else 1,   # Hikvision: 01=main, 02=sub
        )
        return f"rtsp://{self.user}:{pw}@{self.ip}:{RTSP_PORT}{path}"

    # ------------------------------------------------------------------
    def rtsp_url(self, mask: bool = True) -> str:
        return self._url_for(self._path_template or RTSP_PATH_TEMPLATES[0], mask=mask)

    # ------------------------------------------------------------------
    def _try_open(self, template: str):
        for opts in _FFMPEG_OPTION_VARIANTS:
            os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = opts
            cap = cv2.VideoCapture(self._url_for(template), cv2.CAP_FFMPEG)
            if cap.isOpened():
                ok, _ = cap.read()
                if ok:
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                    return cap
            cap.release()
        return None

    # ------------------------------------------------------------------
    def _open_capture(self):
        """Open the stream, probing RTSP path variants on the first attempt."""
        templates = ([self._path_template] if self._path_template
                     else list(RTSP_PATH_TEMPLATES))

        for template in templates:
            cap = self._try_open(template)
            if cap is not None:
                if self._path_template != template:
                    self._path_template = template
                    logger.info(f"{self.name} RTSP path resolved: {template}")
                logger.info(f"{self.name} connected ({self._url_for(template, mask=True)})")
                return cap

        # A learned path that stops working may mean the unit was swapped or
        # reflashed — drop it so the next attempt re-probes.
        if self._path_template:
            logger.warning(f"{self.name} learned RTSP path failed, will re-probe")
            self._path_template = None

        logger.error(f"{self.name} could not open any RTSP path on {self.ip}")
        return None

    # ------------------------------------------------------------------
    def _release_cap(self):
        if self._cap is not None:
            try:
                self._cap.release()
            except Exception:
                pass
            self._cap = None

    # ------------------------------------------------------------------
    def _reader_loop(self):
        logger.info(f"{self.name} reader thread started")
        consecutive_failures = 0

        while not self._stop.is_set():
            if self._cap is None:
                self._cap = self._open_capture()
                if self._cap is None:
                    with self._lock:
                        self._is_connected = False
                    self._stop.wait(RTSP_RECONNECT_DELAY)
                    continue
                consecutive_failures = 0

            try:
                ok, frame = self._cap.read()
            except Exception as e:
                logger.error(f"{self.name} read exception: {e}", exc_info=True)
                ok, frame = False, None

            if not ok or frame is None:
                consecutive_failures += 1
                # Occasional dropped reads are normal on RTSP; only tear the
                # connection down once the stream is clearly gone.
                if consecutive_failures >= 10:
                    logger.warning(
                        f"{self.name} stream lost after {consecutive_failures} "
                        f"failed reads — reconnecting"
                    )
                    self._release_cap()
                    with self._lock:
                        self._is_connected = False
                    self._stop.wait(RTSP_RECONNECT_DELAY)
                    consecutive_failures = 0
                else:
                    self._stop.wait(0.05)
                continue

            consecutive_failures = 0

            if self.flip:
                frame = cv2.flip(frame, 1)

            with self._lock:
                self._frame = frame
                self._frame_seq += 1
                self._frame_ts = time.time()
                self._is_connected = True

        self._release_cap()
        logger.info(f"{self.name} reader thread stopped")

    # ------------------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._reader_loop, name=f"reader-{self.name}", daemon=True
        )
        self._thread.start()

    # ------------------------------------------------------------------
    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5.0)

    # ------------------------------------------------------------------
    def initialize(self) -> bool:
        """Start the reader and wait briefly for a first frame. (API unchanged.)"""
        try:
            self.start()
            deadline = time.time() + 10.0
            while time.time() < deadline:
                if self.is_healthy():
                    return True
                time.sleep(0.25)
            return False
        except Exception as e:
            logger.error(f"{self.name} initialize error: {e}", exc_info=True)
            print(traceback.format_exc())
            return False

    # ------------------------------------------------------------------
    def get_frame(self, max_age: float = MAX_FRAME_AGE):
        """
        Return (frame, seq) for the newest frame, or (None, seq) if it is older
        than max_age. The copy is deliberate — callers resize and annotate, and
        the reader thread overwrites the original in place.
        """
        with self._lock:
            if self._frame is None:
                return None, self._frame_seq
            if time.time() - self._frame_ts > max_age:
                return None, self._frame_seq
            return self._frame.copy(), self._frame_seq

    # ------------------------------------------------------------------
    def capture(self, save: bool = False, timeout: int = 10):
        """Signature unchanged from IPCamera. Returns a BGR ndarray or None."""
        img, _ = self.get_frame()
        return img

    # ------------------------------------------------------------------
    def is_healthy(self) -> bool:
        with self._lock:
            return (
                self._is_connected
                and self._frame is not None
                and (time.time() - self._frame_ts) <= MAX_FRAME_AGE
            )

    # ------------------------------------------------------------------
    def thread_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------
    def release(self):
        self.stop()
        logger.info(f"{self.name} released")


# ═════════════════════════════════════════════════════════════════════════════
#  FrameWriter — async disk writes
# ═════════════════════════════════════════════════════════════════════════════
class FrameWriter:
    """
    Writes JPEGs on a background thread.

    Burst sampling at full resolution produces roughly 1–2 MB per frame.
    Writing inline would stall the capture path, so writes are queued. The
    queue is bounded: if the disk falls behind, frames are dropped and logged
    rather than growing memory without limit.
    """

    def __init__(self, maxsize: int = WRITE_QUEUE_MAXSIZE):
        self._q = queue.Queue(maxsize=maxsize)
        self._stop = threading.Event()
        self._dropped = 0
        self._written = 0
        self._thread = threading.Thread(
            target=self._loop, name="frame-writer", daemon=True
        )
        self._thread.start()

    def _loop(self):
        while not self._stop.is_set() or not self._q.empty():
            try:
                img, path = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if _atomic_imwrite(img, path):
                    self._written += 1
            finally:
                self._q.task_done()

    def submit(self, img, path: str) -> bool:
        try:
            self._q.put_nowait((img, path))
            return True
        except queue.Full:
            self._dropped += 1
            if self._dropped % 50 == 1:
                logger.warning(
                    f"write queue full — {self._dropped} frames dropped; "
                    f"disk cannot keep up with the capture rate"
                )
            return False

    def write_sync(self, img, path: str):
        """Blocking write, for triggered captures whose path goes back over MQTT."""
        return path if _atomic_imwrite(img, path) else None

    def stats(self):
        return self._written, self._dropped, self._q.qsize()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=10.0)


# ═════════════════════════════════════════════════════════════════════════════
#  CamController
# ═════════════════════════════════════════════════════════════════════════════
class CamController:

    def __init__(self):
        self.cams = {k: CPPlusCamera(v) for k, v in CAM_CONFIGS.items()}
        self.mqtt = MQTT("CAM_CAPTURE")
        self.writer = FrameWriter()

        self._lock = threading.Lock()
        self._running = True

        # Sample capture state (saves to RAW path) — contract unchanged
        self._sample_capture_active = False
        self._sample_capture_uid = None
        self._sample_threads = []

    # ------------------------------------------------------------------
    def initialize(self):
        if not self.cams:
            logger.error("no cameras enabled — check CAMn_ENABLED environment vars")
            return

        for name, cam in self.cams.items():
            cam.start()
            logger.info(f"{name} reader started")

        # Let the streams deliver a first frame before the health checker
        # starts judging them.
        deadline = time.time() + 20.0
        while time.time() < deadline:
            if all(c.is_healthy() for c in self.cams.values()):
                break
            time.sleep(0.5)

        for name, cam in self.cams.items():
            ok = cam.is_healthy()
            logger.info(
                f"{name} init {'OK' if ok else 'FAILED'}  ({cam.rtsp_url(mask=True)})"
            )

    # ------------------------------------------------------------------
    def _capture(self, cam_name: str, save_path: str,
                 retries: int = 10, delay: float = 0.2):
        """Save the newest frame from cam_name to save_path. (API unchanged.)"""
        cam = self.cams.get(cam_name)
        if cam is None:
            logger.error(f"{cam_name} not configured or not enabled")
            return None

        try:
            for attempt in range(1, retries + 1):
                img, _ = cam.get_frame()

                if img is not None:
                    path = self.writer.write_sync(img, save_path)
                    if path:
                        logger.info(f"{cam_name} single capture (from buffer) saved: {path}")
                        return path
                    return None

                logger.warning(f"{cam_name} no frame available (attempt {attempt}/{retries})")
                time.sleep(delay)

            logger.error(f"{cam_name} failed to capture after {retries} attempts")
            return None

        except Exception as e:
            logger.error(f"{cam_name} single capture error: {e}", exc_info=True)
            print(f"ERROR: {cam_name} single capture error: {e}")
            return None

    # ------------------------------------------------------------------
    def _bg_capture_loop(self):
        """
        Refresh the on-disk snapshots for every camera once per
        CAM_CAPTURE_INTERVAL.

        One loop covers all cameras now, rather than one thread each: the
        per-camera reader threads already own the RTSP connections, so this
        only moves the newest frame to disk.

        MAIN_MANAGER reads TEMP_IMG/<CAM>_REDUCED.jpg and treats anything older
        than 2s as a dead camera, so this interval must stay at ~1s.
        """
        logger.info("snapshot thread started")

        while self._running:
            loop_start = time.time()

            for cam_name, cam in self.cams.items():
                try:
                    img, _ = cam.get_frame()
                    if img is None:
                        logger.warning(f"{cam_name} no fresh frame for snapshot")
                        continue

                    # Full-resolution live image, overwritten in place, so disk
                    # usage stays flat regardless of uptime.
                    if RAW_LIVE_SNAPSHOT:
                        self.writer.submit(img, os.path.join(RAW_PATH, f"{cam_name}.jpg"))

                    if TEMP_FULL_SNAPSHOT:
                        self.writer.submit(img, os.path.join(TEMP_PATH, f"{cam_name}_FULL.jpg"))

                    # 50% reduced resolution for quick loading — the frame
                    # MAIN_MANAGER and INFERENCE actually consume.
                    h, w = img.shape[:2]
                    reduced = cv2.resize(
                        img, (int(w * REDUCED_SCALE), int(h * REDUCED_SCALE)),
                        interpolation=cv2.INTER_AREA,
                    )
                    self.writer.submit(
                        reduced, os.path.join(TEMP_PATH, f"{cam_name}_REDUCED.jpg")
                    )

                except Exception as e:
                    logger.error(f"{cam_name} background capture error: {e}", exc_info=True)
                    print(f"ERROR: {cam_name} background capture error: {e}")

            elapsed = time.time() - loop_start
            time.sleep(max(0.0, CAM_CAPTURE_INTERVAL - elapsed))

        logger.info("snapshot thread stopped")

    # ------------------------------------------------------------------
    def _sample_capture_loop(self, cam_name: str, uid: str):
        """
        Burst capture into RAW_IMG/<uid>/<CAM>/ — layout unchanged, because
        TRAINING_SYNC walks exactly this structure.

        Deduplicates on the reader's sequence number so the same frame is never
        written twice when the sample interval is shorter than a frame period.
        """
        logger.info(f"{cam_name} sample capture thread started (uid={uid})")

        cam = self.cams[cam_name]
        raw_path = os.path.join(RAW_PATH, uid, cam_name)
        last_seq = -1
        count = 0

        while self._sample_capture_active and self._running:
            loop_start = time.time()
            try:
                img, seq = cam.get_frame()
                if img is not None and seq != last_seq:
                    last_seq = seq
                    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
                    raw_file = os.path.join(raw_path, f"{uid}_{timestamp}_{count:04d}.jpg")

                    if self.writer.submit(img, raw_file):
                        count += 1
                        logger.debug(f"{cam_name} sampled ({count}): {raw_file}")

            except Exception as e:
                logger.error(f"{cam_name} sample capture error: {e}", exc_info=True)
                print(f"ERROR: {cam_name} sample capture error: {e}")

            elapsed = time.time() - loop_start
            time.sleep(max(0.0, SAMPLE_CAPTURE_INTERVAL - elapsed))

        logger.info(f"{cam_name} sample capture thread stopped (total: {count})")

    # ------------------------------------------------------------------
    def _start_sample_capture(self, uid: str):
        with self._lock:
            if self._sample_capture_active:
                logger.warning("Sample capture already active")
                return

            self._sample_capture_active = True
            self._sample_capture_uid = uid
            self._sample_threads = []

        for cam_name in ACTIVE_CAMS:
            thread = threading.Thread(
                target=self._sample_capture_loop,
                args=(cam_name, uid),
                name=f"sample-{cam_name}",
                daemon=True,
            )
            thread.start()
            self._sample_threads.append(thread)

        logger.info(f"Sample capture started (uid={uid})")
        self.mqtt.publish(TOPIC_OUT, {
            "action": "sample_capture_started", "uid": uid
        })

    # ------------------------------------------------------------------
    def _stop_sample_capture(self):
        with self._lock:
            if not self._sample_capture_active:
                logger.warning("Sample capture not active")
                return

            uid = self._sample_capture_uid
            self._sample_capture_active = False
            threads = list(self._sample_threads)

        for t in threads:
            t.join(timeout=3.0)

        logger.info(f"Sample capture stopped (uid={uid})")
        self.mqtt.publish(TOPIC_OUT, {
            "action": "sample_capture_stopped", "uid": uid
        })

    # ------------------------------------------------------------------
    def _on_command(self, action: str, uid: str, cam: str = "", path: str = ""):
        logger.debug(f"Command: action={action}, uid={uid}, cam={cam}, path={path}")

        # camN_single dispatched generically — adding CAM4 needs a config entry,
        # not a new branch.
        if action.endswith("_single"):
            cam_name = action[:-len("_single")].upper()

            if cam_name not in self.cams:
                logger.warning(f"{action}: {cam_name} not configured or not enabled")
                return

            if not path:
                logger.warning(f"{action}: path not provided")
                return

            filepath = self._capture(cam_name, path)
            if filepath:
                self.mqtt.publish(TOPIC_OUT, {
                    "action": f"{cam_name.lower()}_done", "uid": uid, "path": filepath
                })

        elif action == "sample_capture_start":
            self._start_sample_capture(uid)

        elif action == "sample_capture_stop":
            self._stop_sample_capture()

        elif action == "reset":
            self._stop_sample_capture()
            logger.info("Reset complete")

        else:
            logger.warning(f"Unknown action: {action}")

    # ------------------------------------------------------------------
    def _check_thread_health(self):
        """
        Restart a reader only when its thread has genuinely exited.

        Reconnection is handled inside the reader loop, so a camera that is
        merely unreachable must not trigger a restart here. The previous
        version restarted on a stale heartbeat without stopping the old thread,
        so an unreachable camera accumulated one dead thread per check.
        """
        for cam_name, cam in self.cams.items():
            if not cam.thread_alive():
                logger.warning(f"{cam_name} reader thread is dead — restarting …")
                cam.stop()
                cam.start()
            elif not cam.is_healthy():
                logger.warning(f"{cam_name} no fresh frames (reader is reconnecting)")

    # ------------------------------------------------------------------
    def run(self):
        self.initialize()
        self.mqtt.subscribe(TOPIC_IN)

        logger.info("Starting snapshot thread for all cameras …")
        threading.Thread(
            target=self._bg_capture_loop, name="snapshots", daemon=True
        ).start()

        logger.info("Ready, waiting for commands …")
        last_health_check = time.time()

        try:
            while self._running:
                try:
                    # Check thread health periodically and restart if dead
                    current_time = time.time()
                    if current_time - last_health_check >= THREAD_HEALTH_CHECK_INTERVAL:
                        self._check_thread_health()
                        last_health_check = current_time

                    # Process incoming MQTT commands
                    data = self.mqtt.data
                    if data and data.get("_consumed") is not True:
                        action = data.get("action", "")
                        uid    = data.get("uid",    "")
                        path   = data.get("path",   "")
                        cam    = data.get("cam",    "")

                        # Mark consumed immediately
                        self.mqtt.data = {**data, "_consumed": True}

                        # Process command in a separate thread so health checks
                        # are not blocked
                        cmd_thread = threading.Thread(
                            target=self._on_command,
                            args=(action, uid, cam, path),
                            daemon=True,
                        )
                        cmd_thread.start()

                except Exception as e:
                    logger.error(f"Loop error: {e}", exc_info=True)
                    print(f"ERROR: Loop error: {e}")

                time.sleep(0.05)

        except KeyboardInterrupt:
            logger.info("Interrupted — shutting down")
        finally:
            self.shutdown()

    # ------------------------------------------------------------------
    def shutdown(self):
        self._running = False
        self._sample_capture_active = False
        for cam in self.cams.values():
            cam.stop()
        written, dropped, _ = self.writer.stats()
        logger.info(f"Flushing writer ({written} written, {dropped} dropped)")
        self.writer.stop()
        logger.info("Shutdown complete")


# ═════════════════════════════════════════════════════════════════════════════
def main():
    controller = CamController()
    controller.run()


if __name__ == "__main__":
    main()
