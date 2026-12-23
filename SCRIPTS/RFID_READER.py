import socket
import time
import traceback
import os

from datetime import datetime

from DEPENDANT.MQTT import MQTT
from DEPENDANT.LOGGING import initializeLogger
from LOGIC import is_truck_below_line

BASE_FILE_PATH = os.environ.get('BASE_FILE_PATH', '/home/coal_sampling_vikram/VIKRAM_COAL_SAMPLING/PRODUCTION_CODE/COAL_SAMPLING/')
LOGS_PATH = BASE_FILE_PATH + "DEBUG/" + "LOGS/"

# Initialize logger
logger = initializeLogger("RFID_READER", LOGS_PATH=LOGS_PATH)

TCP_IP = "192.168.0.200"
TCP_PORT = 100
BUFFER_SIZE = 1024
DEBOUNCE_WINDOW_SEC = 5.0
RECONNECT_DELAY_SEC = 3.0
TOPIC_OUT = "rfid/status"
TOPIC_SCAN = "rfid/scan_started"   # first tag seen: MAIN_MANAGER starts the number plate OCR
TOPIC_IN = "manager/rfid"

# What goes into the "rfids" list:
#   "FRAME" -> full reader frame, e.g. C80D0034161FA820328C7402C0F58059 (same value used so far)
#   "EPC"   -> tag EPC only,      e.g. 34161FA820328C7402C0F580
RFID_FORMAT = "FRAME"

# VEHICLE_LOGS.RFIDS is VARCHAR(500) (WEB_APP/api/models.py). MAIN_MANAGER stores
# build_rfid_key(rfids, uid): "uid|tag" for one tag, "tag1|tag2|..." for several.
# Only as many tags as fit are published, in first-read order; the rest are logged.
RFIDS_MAX_CHARS = 500
RFIDS_SEPARATOR = "|"

ig_rfids = ["C80700000000000001F8"]
image_path = os.path.join(BASE_FILE_PATH, "TEMP_IMG", "CAM2_REDUCED.jpg")


class RFIDFrameParser:
    """
    Splits the BOXRF BR05M stream into individual tag frames.

    Frame layout (bytes):
        C8 | LEN | 00 | EPC (LEN-1 bytes) | CHK
        CHK = (-(sum of bytes from LEN up to the end of EPC)) & 0xFF
        e.g. C8 0D 00 34161FA820328C7402C0F580 59

    Several frames can arrive in one recv() and a frame can be split across
    two recv() calls; the parser buffers and only returns complete frames
    whose checksum is valid. Works whether the reader sends raw binary
    bytes or the same bytes as ASCII hex text (with any separators).
    """
    HEADER = "C8"
    MIN_LEN = 2
    MAX_LEN = 64
    MAX_BUFFER_CHARS = 4096
    _TEXT_BYTES = set(b"0123456789ABCDEFabcdef \t\r\n|,;:#$@*-_\x00\x02\x03")

    def __init__(self):
        self.reset()

    def reset(self):
        self.hexbuf = ""
        self.text_mode = None   # decided from the first data received

    def feed(self, data):
        if self.text_mode is None:
            self.text_mode = data[:1] != b"\xC8" and all(b in self._TEXT_BYTES for b in data)
            mode = "ASCII hex text" if self.text_mode else "binary"
            print(f"[RFID] Reader data format detected: {mode}")
            logger.info(f"Reader data format detected: {mode}")

        if self.text_mode:
            text = data.decode("ascii", errors="ignore").upper()
            self.hexbuf += "".join(ch for ch in text if ch in "0123456789ABCDEF")
        else:
            self.hexbuf += data.hex().upper()

        frames = self._extract()

        if len(self.hexbuf) > self.MAX_BUFFER_CHARS:
            self.hexbuf = self.hexbuf[-self.MAX_BUFFER_CHARS:]
        return frames

    def _extract(self):
        s = self.hexbuf
        n = len(s)
        step = 1 if self.text_mode else 2   # binary data is byte-aligned
        frames = []
        pos = 0
        while True:
            j = s.find(self.HEADER, pos)
            if j == -1:
                # keep a trailing "C" in text mode in case "C8" is split across reads
                pos = n if step == 2 else max(pos, n - 1)
                break
            if step == 2 and j % 2:
                pos = j + 1
                continue
            if n - j < 4:
                pos = j
                break
            length = int(s[j + 2:j + 4], 16)
            if not (self.MIN_LEN <= length <= self.MAX_LEN):
                pos = j + step
                continue
            end = j + (length + 3) * 2
            if end > n:
                pos = j          # incomplete frame, wait for more data
                break
            frame = bytes.fromhex(s[j:end])
            if ((-sum(frame[1:-1])) & 0xFF) == frame[-1]:
                frames.append(frame)
                pos = end
            else:
                pos = j + step
        self.hexbuf = s[pos:]
        return frames


def frame_to_rfid(frame):
    """Returns (rfid_value, frame_hex, epc_hex) for one parsed frame."""
    frame_hex = frame.hex().upper()
    epc_hex = frame[3:-1].hex().upper()
    rfid = epc_hex if RFID_FORMAT == "EPC" else frame_hex
    return rfid, frame_hex, epc_hex


def rfid_key_length(rfid_list, uid):
    """Length of the value MAIN_MANAGER.build_rfid_key() will write to RFIDS."""
    if len(rfid_list) == 1 and uid:
        return len(uid) + len(RFIDS_SEPARATOR) + len(rfid_list[0])
    return len(RFIDS_SEPARATOR.join(rfid_list))


def fit_rfids(rfid_list, uid):
    """Keeps tags (in first-seen order) while the stored value still fits the DB column."""
    fitted, dropped = [], []
    for r in rfid_list:
        if rfid_key_length(fitted + [r], uid) <= RFIDS_MAX_CHARS:
            fitted.append(r)
        else:
            dropped.append(r)
    return fitted, dropped


def connect_reader():
    """Connects to the reader, retrying until it succeeds."""
    while True:
        try:
            logger.info(f"Connecting to RFID reader at {TCP_IP}:{TCP_PORT}")
            s = socket.create_connection((TCP_IP, TCP_PORT), timeout=5.0)
            s.settimeout(1.0)
            print(f"[RFID] TCP connected to {TCP_IP}:{TCP_PORT}")
            logger.info("TCP connected.")
            return s
        except OSError as e:
            print(f"[RFID] Connect failed ({e}) — retrying in {RECONNECT_DELAY_SEC}s")
            logger.warning(f"Connect failed ({e}) — retrying in {RECONNECT_DELAY_SEC}s")
            time.sleep(RECONNECT_DELAY_SEC)


def main():
    mq = MQTT("RFID_READER")
    mq.subscribe(TOPIC_IN)  # Listen for cycle completion/reset signals

    session_active = False
    session_uid = None
    session_start = None
    last_seen = time.time()
    rfids = []   # ordered: first tag read comes first
    reading_enabled = True  # State machine: True = reading, False = buffer clear mode

    parser = RFIDFrameParser()
    s = connect_reader()

    try:
        while True:

            # ── Check for control messages from MAIN_MANAGER ──
            # Take ALL waiting messages now. A finished cycle sends two, and a late
            # second one would wipe a scan that has just started.
            while True:
                control_msg = mq.pop(TOPIC_IN)
                if not control_msg:
                    break
                action = control_msg.get("action")
                if action in ("cycle_completed", "cycle_reset"):
                    reading_enabled = True
                    rfids.clear()
                    session_active = False
                    print(f"[RFID] Received: {action} — resuming RFID reading")
                    logger.info(f"Received: {action} — resuming RFID reading")
                elif action == "disable_reading":
                    # Retake from the dashboard: MAIN_MANAGER already has the tags
                    reading_enabled = False
                    rfids.clear()
                    session_active = False
                    print("[RFID] Received: disable_reading — paused until the cycle ends")
                    logger.info("Received: disable_reading — paused until the cycle ends")

            try:
                data = s.recv(BUFFER_SIZE)
                if not data:
                    raise ConnectionError("reader closed the connection")

                # Always parse, so partial frames never leak into the next session
                frames = parser.feed(data)

                if reading_enabled:
                    for frame in frames:
                        rfid, frame_hex, epc_hex = frame_to_rfid(frame)

                        if frame_hex in ig_rfids or epc_hex in ig_rfids:
                            continue

                        logger.debug(f"Tag frame={frame_hex}  epc={epc_hex}  rfid={rfid}")

                        if not session_active:
                            session_uid   = datetime.now().strftime("%Y%m%d%H%M%S")
                            last_seen = time.time()
                            session_active = True
                            rfids = []
                            print(f"[RFID] Session started: {session_uid}")
                            logger.info(f"Session started: {session_uid}")
                            mq.publish(TOPIC_SCAN, {"uid": session_uid})

                        if rfid not in rfids:
                            last_seen = time.time()
                            rfids.append(rfid)
                            print(f"[RFID] Tag added: {rfid} (EPC {epc_hex})")
                            logger.info(f"Tag added: {rfid} (EPC {epc_hex})")

                # else: buffer clear mode — frames parsed and discarded

            except socket.timeout:
                pass
            except (ConnectionError, OSError) as e:
                print(f"[RFID] Connection lost ({e}) — reconnecting")
                logger.warning(f"Connection lost ({e}) — reconnecting")
                try:
                    s.close()
                except OSError:
                    pass
                time.sleep(RECONNECT_DELAY_SEC)
                parser.reset()
                s = connect_reader()
            except Exception as e:
                logger.error(f"Recv error: {e}", exc_info=True)
                print(f"ERROR: Recv error: {e}")
                time.sleep(1)

            if session_active and last_seen is not None and reading_enabled:
                idle = time.time() - last_seen
                if idle >= DEBOUNCE_WINDOW_SEC:
                    fitted, dropped = fit_rfids(rfids, session_uid)
                    if dropped:
                        print(f"[RFID] {len(dropped)} tag(s) left out (RFIDS column limit {RFIDS_MAX_CHARS}): {dropped}")
                        logger.warning(f"Session {session_uid}: {len(dropped)} tag(s) left out (RFIDS column limit {RFIDS_MAX_CHARS})")
                        for d in dropped:
                            logger.warning(f"Session {session_uid}: removed RFID {d}")
                    payload = {
                        "uid" : session_uid,
                        "rfids" : fitted,
                        "timestamp" : datetime.now().isoformat(),
                    }
                    mq.publish(TOPIC_OUT, payload)
                    print(f"[RFID] Published {TOPIC_OUT}: {payload}")
                    logger.info(f"Published {TOPIC_OUT}: {payload}")

                    # ── Enter buffer clear mode ──
                    reading_enabled = False
                    session_active = False
                    last_seen = None
                    rfids = []
                    print("[RFID] Session published — entering buffer clear mode (waiting for cycle signal)")
                    logger.info("Session published — entering buffer clear mode")
    finally:
        try:
            s.close()
        except OSError:
            pass


if __name__ == "__main__":
    main()
